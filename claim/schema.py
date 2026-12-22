import graphene
from enum import Enum

from core.models import Officer, MutationLog
from insuree.models import Insuree, Family
from location.models import HealthFacility, Location, LocationManager
from .services import check_unique_claim_code, is_claim_code_generated
import django
from core.schema import signal_mutation_module_validate, signal_mutation_module_after_mutating
from django.db.models import OuterRef, Subquery, Avg, Q
import graphene_django_optimizer as gql_optimizer
from core.schema import OrderedDjangoFilterConnectionField, OfficerGQLType
from core import filter_validity
from core.gql import legacy_row_filters, row_filter_arguments
from core.models import Audits, Validity
from django.db.models.functions import Cast

from .models import Claim, ClaimMutation, ClaimAttachment
from django.utils.translation import gettext as _
from graphene_django.filter import DjangoFilterConnectionField
import ast

# We do need all queries and mutations in the namespace here.
from .gql_queries import *  # lgtm [py/polluting-import]
from .gql_mutations import *  # lgtm [py/polluting-import]
from policy.apps import PolicyConfig
from product.models import Product
from policy.models import Policy
from datetime import timedelta


class Query(graphene.ObjectType):
    claims = OrderedDjangoFilterConnectionField(
        ClaimGQLType,
        diagnosisVariance=graphene.Int(),
        code_is_not=graphene.String(),
        orderBy=graphene.List(of_type=graphene.String),
        items=graphene.List(of_type=graphene.String),
        services=graphene.List(of_type=graphene.String),
        json_ext=graphene.JSONString(),
        attachment_status=graphene.Int(required=False),
        care_type=graphene.String(required=False),
        show_restored=graphene.Boolean(required=False),
        rejection_code=graphene.Int(required=False),
        **row_filter_arguments(),
    )

    claim = graphene.Field(
        ClaimGQLType, 
        id=graphene.Int(), 
        uuid=graphene.UUID()
    )

    claim_attachments = DjangoFilterConnectionField(
        ClaimAttachmentGQLType
    )
    claim_admins = OrderedDjangoFilterConnectionField(
        ClaimAdminGQLType,
        search=graphene.String(),
        region_uuid=graphene.String(),
        district_uuid=graphene.String(),
        **row_filter_arguments(),
    )
    claim_officers = OrderedDjangoFilterConnectionField(
        OfficerGQLType, search=graphene.String(),
        **row_filter_arguments(),
    )

    insuree_name_by_chfid = graphene.String(
        chfId=graphene.String(required=True)
    )

    validate_claim_code = graphene.Field(
        graphene.Boolean,
        claim_code=graphene.String(required=True),
        description="Checks that the specified claim code is unique."
    )
    fsp_from_claim = graphene.Field(
        HealthFacilityGQLType,
        insuree_code=graphene.String(required=True),
        date_claimed=graphene.Date(required=True),
        description="Return FSP of insuree during creation of the claim."
    )

    claim_with_same_diagnosis = OrderedDjangoFilterConnectionField(
        ClaimGQLType,
        icd=graphene.String(required=True),
        chfid=graphene.String(required=True),
        description="Return last claim (date claimed) with identical diagnosis for given insuree.",
        **row_filter_arguments(),
    )

    claim_attachment_type = DjangoFilterConnectionField(
        ClaimAttachmentTypeGQLType
    )
    
    pregnancy_age = graphene.Field(
        PregnancyAgeGQLType,
        claim_date_to=graphene.DateTime(required=True),
        family_id=graphene.Int(required=True),
        product=graphene.Int(required=True)
    )

    claim_history = OrderedDjangoFilterConnectionField(
        ClaimGQLType,
        claim_uuid=graphene.String(required=True),
        diagnosisVariance=graphene.Int(),
        code_is_not=graphene.String(),
        orderBy=graphene.List(of_type=graphene.String),
        items=graphene.List(of_type=graphene.String),
        services=graphene.List(of_type=graphene.String),
        json_ext=graphene.JSONString(),
        attachment_status=graphene.Int(required=False),
        care_type=graphene.String(required=False),
        show_restored=graphene.Boolean(required=False),
        rejection_code=graphene.Int(required=False),
        **row_filter_arguments(),
    )

    def resolve_insuree_name_by_chfid(self, info, **kwargs):
        if not info.context.user.has_perms(ClaimConfig.gql_mutation_create_claims_perms)\
                and not info.context.user.has_perms(ClaimConfig.gql_mutation_update_claims_perms):
            raise PermissionDenied(_("unauthorized"))
        chf_id = kwargs.get('chfId')
        insuree = Insuree.objects\
            .filter(validity_to__isnull=True, chf_id=chf_id)\
            .values('last_name', 'other_names')\
            .first()
        if insuree:
            insuree_name = f"{insuree['other_names']} {insuree['last_name']}"
        else:
            insuree_name = ""
        return insuree_name

    def resolve_validate_claim_code(self, info, **kwargs):
        if not info.context.user.has_perms(ClaimConfig.gql_query_claims_perms):
            raise PermissionDenied(_("unauthorized"))
        errors = check_unique_claim_code(code=kwargs['claim_code'])
        return False if errors else True

    def resolve_claim(self, info, id=None, uuid=None, **kwargs):
        # the right is required whatever ROW_SECURITY says (reference H05)
        if not info.context.user.has_perms(ClaimConfig.gql_query_claims_perms):
            raise PermissionDenied(_("unauthorized"))
        # scoped lookup: a claim outside the user's scope reads as null (was an IDOR)
        claims = Claim.get_queryset(Claim.objects.all(), info.context.user)
        if id is not None:
            return claims.filter(id=id).first()
        if uuid is not None:
            return claims.filter(uuid=uuid).first()

    def resolve_claims(self, info, **kwargs):
        class AttachmentStatusEnum(Enum):
            NONE = 0
            WITH = 1
            WITHOUT = 2
        if not info.context.user.has_perms(ClaimConfig.gql_query_claims_perms):
            raise PermissionDenied(_("unauthorized"))
        query = Claim.objects
        filters = []

        show_restored = kwargs.get("show_restored", None)
        if show_restored:
            filters.append(Q(restore__isnull=False))

        items = kwargs.get("items", None)
        services = kwargs.get("services", None)

        show_restored = kwargs.get("show_restored", None)
        if show_restored:
            filters.append(Q(restore__isnull=False))
        if items:
            filters.append(Q(items__item__code__in=items))

        if services:
            filters.append(Q(services__service__code__in=services))

        attachment_status = kwargs.get("attachment_status", 0)
        if attachment_status == AttachmentStatusEnum.WITH.value:
            filters.append(Q(attachments__isnull=False))
        elif attachment_status == AttachmentStatusEnum.WITHOUT.value:
            filters.append(Q(attachments__isnull=True))

        care_type = kwargs.get("care_type", None)

        if care_type:
            filters.append(Q(care_type=care_type))

        json_ext = kwargs.get("json_ext", None)

        if json_ext:
            filters.append(Q(json_ext__jsoncontains=json_ext))
        variance = kwargs.get("diagnosisVariance", None)
        if variance:
            from core import datetime, datetimedelta

            last_year = datetime.date.today() + datetimedelta(years=-1)
            diag_avg = (
                Claim.objects.filter(*filter_validity(**kwargs))
                .filter(date_claimed__gt=last_year)
                .values("icd__code")
                .filter(icd__code=OuterRef("icd__code"))
                .annotate(diag_avg=Avg("approved"))
                .values("diag_avg")
            )
            variance_filter = Q(claimed__gt=(
                1 + variance / 100) * Subquery(diag_avg))
            if not ClaimConfig.gql_query_claim_diagnosis_variance_only_on_existing:
                diags = (
                    Claim.objects.filter(*filter_validity(**kwargs))
                    .filter(date_claimed__gt=last_year)
                    .values("icd__code")
                    .distinct()
                )
                variance_filter = Q(variance_filter | ~Q(icd__code__in=diags))
            filters.append(variance_filter)    
        #filtered already in get_queryser
        #query = query.filter(
        #            LocationManager().build_user_location_filter_query( info.context.user._u, prefix='health_facility__location') 
        #        )
        rejection_code = kwargs.get("rejection_code", None)
        if rejection_code:
            filters.append(Q(services__rejection_reason=rejection_code))
        code_is_not = kwargs.get("code_is_not", None)
        
        if len(filters): 
            # Apply DISTINCT to avoid duplicates caused by joins (e.g., multiple services per claim)
            filtered_query = query.filter(*filters).values('id').distinct()
            query = query.filter(id__in=filtered_query)
        if code_is_not:
            query = query.exclude(code=code_is_not)
        
        if len(filters) == 0 and not code_is_not:
            query = query.all()
        return gql_optimizer.query(query, info)

    def resolve_claim_attachments(self, info, **kwargs):
        if not info.context.user.has_perms(ClaimConfig.gql_query_claims_perms):
            raise PermissionDenied(_("unauthorized"))
        return ClaimAttachment.get_queryset(ClaimAttachment.objects.all(), info)

    def resolve_claim_admins(
            self,
            info,
            search=None,
            **kwargs
    ):
        if not info.context.user.has_perms(
                ClaimConfig.gql_query_claim_admins_perms
        ):
            raise PermissionDenied(_("unauthorized"))

        hf_filters = [*filter_validity(**kwargs)]
        district_uuid = kwargs.get('district_uuid', None)
        region_uuid = kwargs.get('region_uuid', None)
        if district_uuid is not None:
            hf_filters += [Q(location__uuid=district_uuid)]
        elif region_uuid is not None:
            hf_filters += [Q(location__parent__uuid=region_uuid)]
        if settings.ROW_SECURITY:
            q = LocationManager().build_user_location_filter_query( info.context.user._u, prefix='location', loc_types=['D'])
            if q:
                hf_filters += [q]

        user_health_facility = HealthFacility.objects.filter(*hf_filters)

        # the claim admins' own validity is applied by ClaimAdmin.get_queryset (OP-2029):
        # live ones unless isDeleted / showHistory say otherwise
        legacy_row_filters(info, kwargs, validity=Validity.NOW)
        filters = []
        if user_health_facility:
            filters += [Q(health_facility__in=user_health_facility)]

        if search:
            filters += [Q(code__icontains=search) |
                        Q(last_name__icontains=search) |
                        Q(other_names__icontains=search)]

        return ClaimAdmin.objects.filter(*filters)

    def resolve_claim_officers(self, info, search=None, **kwargs):
        if not info.context.user.has_perms(ClaimConfig.gql_query_claim_officers_perms):
            raise PermissionDenied(_("unauthorized"))

        # live officers unless isDeleted / showHistory say otherwise: Officer.get_queryset
        # (OP-2029), through OfficerGQLType
        legacy_row_filters(info, kwargs, validity=Validity.NOW)
        qs = Officer.objects.all()
        if settings.ROW_SECURITY:
            # only the officers of the user's districts (an officer's location is a district)
            qs = qs.filter(LocationManager().build_user_location_filter_query(
                info.context.user._u, prefix='location', loc_types=['D']))

        if search is not None:
            qs = qs.filter(
                Q(code__icontains=search)
                | Q(last_name__icontains=search)
                | Q(other_names__icontains=search)
            )
        return qs

    def resolve_fsp_from_claim(self, info, **kwargs):
        if not info.context.user.has_perms(ClaimConfig.gql_query_claim_officers_perms):
            raise PermissionDenied(_("unauthorized"))
        insuree = Insuree.get_queryset(Insuree.objects.all(), info.context.user).filter(
            chf_id=kwargs['insuree_code'],
            *filter_validity(validity=kwargs['date_claimed']),
        ).first()
        # an insuree outside the user's scope reads as unknown
        return insuree.health_facility if insuree else None

    def resolve_claim_with_same_diagnosis(self, info, **kwargs):
        if not info.context.user.has_perms(ClaimConfig.gql_query_claim_officers_perms):
            raise PermissionDenied(_("unauthorized"))

        # row security and the claim's own validity are applied by ClaimGQLType ->
        # Claim.get_queryset (OP-2029): live claims unless isDeleted / showHistory say otherwise
        legacy_row_filters(info, kwargs, validity=Validity.NOW)
        qs = Claim.objects.filter(icd__code=kwargs['icd'], icd__validity_to__isnull=True,
                                  insuree__chf_id=kwargs['chfid'], insuree__validity_to__isnull=True,
                                  ).order_by("date_claimed")
        return qs

    def resolve_pregnancy_age(self, info, claim_date_to, family_id, product, **kwargs):
        user = info.context.user
        if not user.has_perms(PolicyConfig.gql_query_policies_perms):
            raise PermissionDenied(_("unauthorized"))

        family = Family.objects.get(id=family_id)

        product_obj = Product.objects.filter(
            Q(validity_to__isnull=True),
            Q(id=product) | Q(legacy_id=product),
        ).order_by('-validity_from').first()
        if not product_obj:
            raise ValidationError("Provided product not available")

        claim_date = claim_date_to.date()
        policy = Policy.objects.filter(
            family=family,
            product=product_obj,
            start_date__lte=claim_date,
            expiry_date__gte=claim_date,
            status=Policy.STATUS_ACTIVE,
        ).order_by('-start_date').first()

        if not policy or policy.pregnancy_age is None:
            return PregnancyAgeGQLType(
                pregnancy_age=None,
                claim_date_to=claim_date_to,
                family_id=family_id,
                product=product,
                )

        start = policy.start_date
        end = claim_date
        monday_start = start - timedelta(days=start.weekday())
        monday_end = end - timedelta(days=end.weekday())
        weeks_passed = (monday_end - monday_start).days // 7
        pregnancy_age = policy.pregnancy_age + weeks_passed

        return PregnancyAgeGQLType(
            pregnancy_age=pregnancy_age,
            claim_date_to=claim_date_to,
            family_id=family_id,
            product=product,
        )

    def resolve_claim_history(self, info, **kwargs):
        claim_uuid = kwargs.get('claim_uuid')

        try:
            target_claim = Claim.objects.get(uuid=claim_uuid)
        except Claim.DoesNotExist:
            return Claim.objects.none()

        if (
            not info.context.user.has_perms(ClaimConfig.gql_query_claims_perms)
            and settings.ROW_SECURITY
        ):
            raise PermissionDenied(_("unauthorized"))

        # the history of a claim is every non-live row with its code: the audit copies
        # and the claim itself once deleted -- applied by Claim.get_queryset (OP-2029)
        legacy_row_filters(info, kwargs, validity=Validity.DELETED_NOW, audits=Audits.ALL)
        query = Claim.objects.filter(code=target_claim.code)

        filters = []

        if "care_type" in kwargs and kwargs["care_type"]:
            filters.append(Q(care_type=kwargs["care_type"]))

        if "attachment_status" in kwargs:
            status = kwargs["attachment_status"]
            if status == 1:  # WITH
                filters.append(Q(attachments__isnull=False))
            elif status == 2:  # WITHOUT
                filters.append(Q(attachments__isnull=True))

        if "code_is_not" in kwargs and kwargs["code_is_not"]:
            filters.append(~Q(code=kwargs["code_is_not"]))

        if filters:
            query = query.filter(*filters).distinct()

        return gql_optimizer.query(query, info)


class Mutation(graphene.ObjectType):
    create_claim = CreateClaimMutation.Field()
    update_claim = UpdateClaimMutation.Field()
    create_claim_attachment = CreateAttachmentMutation.Field()
    update_claim_attachment = UpdateAttachmentMutation.Field()
    delete_claim_attachment = DeleteAttachmentMutation.Field()
    submit_claims = SubmitClaimsMutation.Field()
    select_claims_for_feedback = SelectClaimsForFeedbackMutation.Field()
    deliver_claim_feedback = DeliverClaimFeedbackMutation.Field()
    bypass_claims_feedback = BypassClaimsFeedbackMutation.Field()
    skip_claims_feedback = SkipClaimsFeedbackMutation.Field()
    select_claims_for_review = SelectClaimsForReviewMutation.Field()
    save_claim_review = SaveClaimReviewMutation.Field()
    deliver_claims_review = DeliverClaimsReviewMutation.Field()
    bypass_claims_review = BypassClaimsReviewMutation.Field()
    skip_claims_review = SkipClaimsReviewMutation.Field()
    process_claims = ProcessClaimsMutation.Field()
    delete_claims = DeleteClaimsMutation.Field()
    reject_claims = RejectClaimsMutation.Field()


def on_claim_mutation(sender, **kwargs):
    uuids = kwargs["data"].get("uuids", [])
    if not uuids:
        uuid = kwargs["data"].get("claim_uuid", None)
        uuids = [uuid] if uuid else []
    if not uuids:
        return []
    impacted_claims = Claim.objects.filter(uuid__in=uuids).all()
    for claim in impacted_claims:
        ClaimMutation.objects.create(
            claim=claim, mutation_id=kwargs["mutation_log_id"])
    return []


def on_claim_after_mutation(sender, **kwargs):
    if kwargs.get('error_messages', None):
        return []
    elif kwargs.get('mutation_class', None) != 'CreateClaimMutation':
        return []
    if 'data' in kwargs and is_claim_code_generated(kwargs['data']):
        data = kwargs['data']
        mutation_log_id = kwargs.get('mutation_log_id')
        mutation_log = MutationLog.objects.filter(id=mutation_log_id).first() if mutation_log_id else None
        if mutation_log is None and data.get('client_mutation_id'):
            mutation_log = MutationLog.objects.filter(client_mutation_id=data['client_mutation_id']).first()
        if mutation_log is None:
            logger.error("Mutation log not found for the created claim, the generated code is not recorded")
            return []
        # The generated code is read from the created claim: mobile requests do not carry the
        # "autogenerate" flag, so core does not merge the generated code into `data` for them.
        claim_mutation = ClaimMutation.objects.filter(mutation=mutation_log).select_related('claim').first()
        if claim_mutation:
            code = claim_mutation.claim.code
        elif data.get('autogenerate'):
            # Reachable: `data` is core's dict. async_mutate receives a copy (mutation_data = data.copy()),
            # so assign_claim_code removes "autogenerate" from that copy only, and core merges the
            # mutation result (generated code) into this dict for flagged requests.
            code = data.get('code')
        else:
            # e.g. a mobile claim: data['code'] is the code typed by the user, not the generated one
            logger.error("Created claim not linked to mutation log %s, the generated code is not recorded",
                         mutation_log.id)
            return []
        mutation_log.client_mutation_label = (
            data.get('client_mutation_label') if data.get('autogenerate') else f"Create Claim - {code}"
        )
        mutation_log.autogenerated_code = code
        mutation_log.save()
    return []


def bind_signals():
    signal_mutation_module_validate["claim"].connect(on_claim_mutation)
    signal_mutation_module_after_mutating["claim"].connect(on_claim_after_mutation)
