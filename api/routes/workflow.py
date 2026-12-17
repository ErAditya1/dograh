import json
import re
import uuid
from datetime import datetime
from typing import Annotated, Any, Dict, List, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query
from fastapi.responses import StreamingResponse
from httpx import HTTPStatusError, RequestError
from sqlalchemy import and_, delete, func, select, text, update
from sqlalchemy.orm import selectinload
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from api.constants import DEPLOYMENT_MODE
from api.db import db_client
from api.db.agent_trigger_client import TriggerPathConflictError
from api.db.models import UserModel, WorkflowDefinitionModel, WorkflowModel, WorkflowRunModel
from api.db.workflow_template_client import WorkflowTemplateClient
from api.enums import (
    CallType,
    PostHogEvent,
    StorageBackend,
    WorkflowRunMode,
    WorkflowStatus,
)
from api.schemas.ai_model_configuration import OrganizationAIModelConfigurationV2
from api.schemas.copilot import (
    AgentCopilotResponse,
    CopilotChatRequest,
    InCanvasCopilotRequest,
    InCanvasCopilotResponse,
)
from api.schemas.workflow import WorkflowRunResponseSchema
from api.schemas.workflow_configurations import WorkflowConfigurationDefaults
from api.sdk_expose import sdk_expose
from api.services.auth.depends import get_superuser, get_user
from api.services.workflow.copilot_service import (
    generate_workflow_from_template_llm,
    process_copilot_turn,
    process_in_canvas_copilot_turn,
)
from api.mcp_server.ts_bridge import TsBridgeError
from api.schemas.prompt_preview import (
    PromptPreviewRequest,
    PromptPreviewResponse,
    PromptReplayRequest,
    PromptReplayResponse,
)
from api.schemas.workflow import (
    WorkflowLayoutRequest,
    WorkflowLayoutResponse,
    WorkflowRunResponseSchema,
)
from api.schemas.workflow_configurations import WorkflowConfigurationDefaults
from api.sdk_expose import sdk_expose
from api.services.authz.context import (
    AuthContext,
    ensure_permission,
    get_auth_context,
    require,
)
from api.services.authz.permissions import Perm
from api.services.authz.redaction import redact_run, redact_runs
from api.services.configuration.ai_model_configuration import (
    WORKFLOW_MODEL_CONFIGURATION_V2_OVERRIDE_KEY,
)
from api.services.configuration.masking import (
    mask_workflow_configurations,
    mask_workflow_definition,
    merge_workflow_api_keys,
)
from api.services.mps_service_key_client import mps_service_key_client
from api.services.posthog_tenant import capture_tenant_event
from api.services.reports import generate_workflow_report_csv
from api.services.storage import storage_fs
from api.services.workflow.configuration_policy import (
    ExternalPBXConfigurationDisabledError,
    WorkflowConfigurationNotFoundError,
    apply_external_pbx_mapping_policy,
)
from api.services.workflow.dto import ReactFlowDTO, sanitize_workflow_definition
from api.services.workflow.duplicate import duplicate_workflow
from api.services.workflow.errors import ItemKind, WorkflowError
from api.services.workflow.greeting_validation import validate_greeting_recordings
from api.services.workflow.initial_context import run_template_context
from api.services.workflow.jinja_validation import (
    validate_workflow_jinja_templates,
)
from api.services.workflow.layout import tidy_positions
from api.services.workflow.prompt_preview import (
    PromptPreviewGraphError,
    build_prompt_preview,
    prewarm_published_prompts,
)
from api.services.workflow.run_creation import prepare_workflow_run_inputs
from api.services.workflow.run_usage_response import (
    format_public_cost_info,
    format_public_usage_info,
)
from api.services.workflow.tool_name_validation import (
    validate_workflow_tool_name_collisions,
)
from api.services.workflow.trigger_paths import (
    TriggerPathIssue,
    ensure_trigger_paths,
    extract_trigger_paths,
    regenerate_trigger_uuids,
    trigger_path_to_node_id,
    validate_trigger_paths,
)
from api.services.workflow.workflow_graph import (
    WorkflowGraph,
    validate_node_instance_constraints,
    validate_unique_transition_tool_names,
)
from api.utils.artifacts import artifact_url
from api.utils.recording_artifacts import (
    get_recording_storage_key,
    has_recording_track,
)

router = APIRouter(prefix="/workflow")


class ValidateWorkflowResponse(BaseModel):
    is_valid: bool
    errors: list[WorkflowError]


def _trigger_conflict_http_exception(
    workflow_definition: dict | None, conflicting_paths: list[str]
) -> HTTPException:
    """Build a 409 with the same detail shape as validate's 422 so the editor
    can highlight the offending trigger node(s) using the same code path."""
    path_to_node = (
        trigger_path_to_node_id(workflow_definition) if workflow_definition else {}
    )
    errors: list[WorkflowError] = [
        WorkflowError(
            kind=ItemKind.node,
            id=path_to_node.get(p),
            field="data.trigger_path",
            message=(
                "Trigger path is already in use. Please choose another one "
                "or leave empty to use a unique one generated by the server."
            ),
        )
        for p in conflicting_paths
    ]
    return HTTPException(
        status_code=409,
        detail=ValidateWorkflowResponse(is_valid=False, errors=errors).model_dump(),
    )


def _trigger_path_validation_http_exception(
    issues: list[TriggerPathIssue],
) -> HTTPException:
    errors = [
        WorkflowError(
            kind=ItemKind.node,
            id=issue.node_id,
            field="data.trigger_path",
            message=issue.message,
        )
        for issue in issues
    ]
    return HTTPException(
        status_code=422,
        detail=ValidateWorkflowResponse(is_valid=False, errors=errors).model_dump(),
    )


async def _validate_workflow_definition(
    workflow_definition: dict | None,
    organization_id: int,
    exclude_workflow_id: int | None = None,
) -> list[WorkflowError]:
    """Run DTO, greeting, graph, tool-name, and trigger checks on a definition.

    Returns the list of errors (empty if the definition is valid). This is
    the single source of truth for "is this workflow valid?" — used by the
    /validate route (read-only audit) and the /publish route (gate).
    """
    errors: list[WorkflowError] = []
    if not workflow_definition:
        return errors

    # ----------- DTO Validation ------------
    dto: ReactFlowDTO | None = None
    try:
        dto = ReactFlowDTO.model_validate(workflow_definition)
    except ValidationError as exc:
        errors.extend(_transform_schema_errors(exc, workflow_definition))

    errors.extend(validate_greeting_recordings(workflow_definition))

    # ----------- Graph Validation if DTO is valid ------------
    try:
        if dto:
            WorkflowGraph(dto)
    except ValueError as e:
        errors.extend(e.args[0])

    # ----------- Trigger Path Format Check ------------
    for issue in validate_trigger_paths(workflow_definition):
        errors.append(
            WorkflowError(
                kind=ItemKind.node,
                id=issue.node_id,
                field="data.trigger_path",
                message=issue.message,
            )
        )

    # ----------- Jinja Template Syntax Check ------------
    errors.extend(validate_workflow_jinja_templates(workflow_definition))

    errors.extend(
        await validate_workflow_tool_name_collisions(
            workflow_definition,
            organization_id,
        )
    )

    # ----------- Trigger Path Conflict Check ------------
    trigger_paths = extract_trigger_paths(workflow_definition)
    if trigger_paths:
        conflicts = await db_client.check_trigger_path_conflicts(
            trigger_paths=trigger_paths,
            exclude_workflow_id=exclude_workflow_id,
        )
        if conflicts:
            path_to_node = trigger_path_to_node_id(workflow_definition)
            for conflicting_path in conflicts:
                errors.append(
                    WorkflowError(
                        kind=ItemKind.node,
                        id=path_to_node.get(conflicting_path),
                        field="data.trigger_path",
                        message=(
                            "Trigger path is already in use. Please choose "
                            "another one or leave empty to use a unique one "
                            "generated by the server."
                        ),
                    )
                )

    return errors


def _validation_errors_http_exception(
    errors: list[WorkflowError], status_code: int = 422
) -> HTTPException:
    """Wrap a list of validation errors in the response shape clients expect."""
    return HTTPException(
        status_code=status_code,
        detail=ValidateWorkflowResponse(is_valid=False, errors=errors).model_dump(),
    )


def _node_instance_validation_errors(
    workflow_definition: dict | None,
) -> list[WorkflowError]:
    """Validate spec-driven max_instances without requiring a complete draft."""
    if not workflow_definition:
        return []
    nodes = workflow_definition.get("nodes")
    if not isinstance(nodes, list):
        return []

    node_types = [
        node.get("type")
        for node in nodes
        if isinstance(node, dict) and isinstance(node.get("type"), str)
    ]
    return validate_node_instance_constraints(
        node_types,
        enforce_min_instances=False,
    )


def _transition_tool_name_validation_errors(
    workflow_definition: dict | None,
) -> list[WorkflowError]:
    """Validate transition names without requiring a complete draft DTO."""
    if not workflow_definition:
        return []
    edges = workflow_definition.get("edges")
    if not isinstance(edges, list):
        return []

    transitions: list[tuple[str, str, str]] = []
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        edge_id = edge.get("id")
        source = edge.get("source")
        data = edge.get("data")
        label = data.get("label") if isinstance(data, dict) else None
        if (
            isinstance(edge_id, str)
            and isinstance(source, str)
            and isinstance(label, str)
            and label
        ):
            transitions.append((edge_id, source, label))

    return validate_unique_transition_tool_names(transitions)


class CallDispositionCodes(BaseModel):
    disposition_codes: list[str] = []


class WorkflowResponse(BaseModel):
    id: int
    name: str
    status: str
    created_at: datetime
    workflow_definition: dict
    current_definition_id: int | None
    template_context_variables: dict | None = None
    call_disposition_codes: CallDispositionCodes | None = None
    total_runs: int | None = None
    workflow_configurations: dict | None = None
    version_number: int | None = None
    version_status: str | None = None
    workflow_uuid: str | None = None
    # Analytics attribution: how the agent was first created ("builder" |
    # "template" | "blank" | "unknown") and whether the builder was later used
    # to edit it. Used to stamp workflow_origin on editor/test events.
    created_via: str | None = None
    builder_edited: bool = False


class WorkflowListResponse(BaseModel):
    """Lightweight response for workflow listings (excludes large fields)."""

    id: int
    name: str
    status: str
    created_at: datetime
    total_runs: int
    folder_id: int | None = None
    workflow_uuid: str | None = None
    user_id: int | None = None
    is_admin_created: bool | None = None


class MoveWorkflowToFolderRequest(BaseModel):
    """Move a workflow into a folder, or to "Uncategorized" when null."""

    folder_id: int | None = None


class WorkflowCountResponse(BaseModel):
    """Response for workflow count endpoint."""

    total: int
    active: int
    archived: int
    uncategorized: int


class WorkflowTemplateResponse(BaseModel):
    id: int
    template_name: str
    template_description: str
    template_json: dict
    created_at: datetime


class CreateWorkflowRequest(BaseModel):
    name: str
    workflow_definition: dict


class DuplicateTemplateRequest(BaseModel):
    template_id: int
    workflow_name: str


class UpdateWorkflowRequest(BaseModel):
    name: str | None = None
    workflow_definition: dict | None = None
    template_context_variables: dict | None = None
    # Typed so field constraints (e.g. the max_call_duration cap) are
    # enforced by FastAPI; extra="allow" keeps passthrough keys like
    # model_configuration_override intact.
    workflow_configurations: WorkflowConfigurationDefaults | None = None


class PublishWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version_name: (
        Annotated[
            str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
        ]
        | None
    ) = None
    change_description: (
        Annotated[
            str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
        ]
        | None
    ) = None


class UpdateWorkflowVersionMetadataRequest(PublishWorkflowRequest):
    """Omitted fields are preserved; null clears a release note."""


class WorkflowVersionMetadataResponse(BaseModel):
    id: int
    version_name: str | None
    change_description: str | None


class WorkflowVersionResponse(BaseModel):
    id: int
    version_number: int
    status: str
    created_at: datetime
    published_at: datetime | None = None
    version_name: str | None = None
    change_description: str | None = None
    workflow_json: dict
    workflow_configurations: dict | None = None
    template_context_variables: dict | None = None


class UpdateWorkflowStatusRequest(BaseModel):
    status: str  # "active" or "archived"


class CreateWorkflowRunRequest(BaseModel):
    mode: str
    name: str


class CreateWorkflowRunResponse(BaseModel):
    id: int
    workflow_id: int
    name: str
    mode: str
    created_at: datetime
    definition_id: int
    initial_context: dict | None = None


class CreateWorkflowTemplateRequest(BaseModel):
    call_type: Literal[CallType.INBOUND.value, CallType.OUTBOUND.value]
    use_case: str
    activity_description: str


@router.post("/layout", response_model=WorkflowLayoutResponse)
async def layout_workflow(
    payload: WorkflowLayoutRequest,
    user: UserModel = Depends(require(Perm.WORKFLOWS_WRITE)),
):
    """Tidy Up positions for an unsaved canvas, using the same layout applied
    when an agent is first created. Nothing is persisted."""
    try:
        positions = await tidy_positions(
            [node.model_dump() for node in payload.nodes],
            [edge.model_dump() for edge in payload.edges],
            rankdir=payload.rankdir,
        )
    except TsBridgeError as exc:
        logger.warning(f"Tidy Up layout failed: {exc}")
        raise HTTPException(503, "Layout is unavailable right now. Try again.")
    return WorkflowLayoutResponse(positions=positions)


@router.post("/{workflow_id}/validate")
async def validate_workflow(
    workflow_id: int,
    user: UserModel = Depends(require(Perm.WORKFLOWS_WRITE)),
) -> ValidateWorkflowResponse:
    """
    Validate all nodes in a workflow to ensure they have required fields.

    Args:
        workflow_id: The ID of the workflow to validate
        user: The authenticated user

    Returns:
        Object indicating if workflow is valid and any invalid nodes/edges
    """
    workflow = await db_client.get_workflow(
        workflow_id, organization_id=user.selected_organization_id
    )

    if workflow is None:
        raise HTTPException(
            status_code=404, detail=f"Workflow with id {workflow_id} not found"
        )

    # Validate draft if it exists (user is editing), else validate published
    draft = await db_client.get_draft_version(workflow_id)
    workflow_definition = (
        draft.workflow_json if draft else workflow.released_definition.workflow_json
    )

    errors = await _validate_workflow_definition(
        workflow_definition,
        organization_id=user.selected_organization_id,
        exclude_workflow_id=workflow_id,
    )

    if errors:
        raise _validation_errors_http_exception(errors)

    return ValidateWorkflowResponse(is_valid=True, errors=[])


def _transform_schema_errors(
    exc: ValidationError, workflow_definition: dict
) -> list[WorkflowError]:
    out: list[WorkflowError] = []

    for err in exc.errors():
        loc = err["loc"]
        idx = workflow_definition[loc[0]][loc[1]]["id"]

        kind: ItemKind = ItemKind.node if loc[0] == "nodes" else ItemKind.edge

        out.append(
            WorkflowError(
                kind=kind,
                id=idx,
                field=".".join(str(p) for p in err["loc"][2:]) or None,
                message=err["msg"].capitalize(),
            )
        )
    return out


@router.post(
    "/create/definition",
    **sdk_expose(
        method="create_workflow",
        description="Create a new workflow from a workflow definition.",
    ),
)
async def create_workflow(
    request: CreateWorkflowRequest,
    user: UserModel = Depends(require(Perm.WORKFLOWS_WRITE)),
) -> WorkflowResponse:
    """
    Create a new workflow from the client

    Args:
        request: The create workflow request
        user: The user to create the workflow for
    """
    # Check SaaS plan agent count limit
    from api.services.plan_service import plan_service
    can_create, err_msg = await plan_service.validate_can_create_workflow(
        user.selected_organization_id,
        is_superuser=getattr(user, "is_superuser", False),
    )
    if not can_create:
        raise HTTPException(status_code=403, detail=err_msg)

    # Auto-mint trigger_path for any trigger node that didn't ship one so
    # clients don't need to generate UUIDs themselves.
    workflow_definition = ensure_trigger_paths(request.workflow_definition)
    trigger_path_issues = validate_trigger_paths(workflow_definition)
    if trigger_path_issues:
        raise _trigger_path_validation_http_exception(trigger_path_issues)
    instance_errors = _node_instance_validation_errors(workflow_definition)
    if instance_errors:
        raise _validation_errors_http_exception(instance_errors)
    transition_errors = _transition_tool_name_validation_errors(workflow_definition)
    if transition_errors:
        raise _validation_errors_http_exception(transition_errors)
    tool_name_errors = await validate_workflow_tool_name_collisions(
        workflow_definition,
        user.selected_organization_id,
    )
    if tool_name_errors:
        raise _validation_errors_http_exception(tool_name_errors)

    jinja_errors = validate_workflow_jinja_templates(workflow_definition)
    if jinja_errors:
        raise _validation_errors_http_exception(jinja_errors, status_code=422)

    # Validate trigger path uniqueness BEFORE creating the workflow so we
    # don't leave an orphaned workflow record when the trigger conflicts.
    trigger_paths = (
        extract_trigger_paths(workflow_definition) if workflow_definition else []
    )
    if trigger_paths:
        try:
            await db_client.assert_trigger_paths_available(
                trigger_paths=trigger_paths,
            )
        except TriggerPathConflictError as e:
            raise _trigger_conflict_http_exception(workflow_definition, e.trigger_paths)

    workflow = await db_client.create_workflow(
        request.name,
        workflow_definition,
        user.id,
        user.selected_organization_id,
    )

    await capture_tenant_event(
        distinct_id=str(user.provider_id),
        event=PostHogEvent.WORKFLOW_CREATED,
        organization_id=user.selected_organization_id,
        properties={
            "workflow_uuid": workflow.workflow_uuid,
            "workflow_name": workflow.name,
            "source": "direct",
        },
    )

    if trigger_paths:
        await db_client.sync_triggers_for_workflow(
            workflow_id=workflow.id,
            organization_id=user.selected_organization_id,
            trigger_paths=trigger_paths,
        )

    return {
        "id": workflow.id,
        "name": workflow.name,
        "status": workflow.status,
        "created_at": workflow.created_at,
        "workflow_definition": mask_workflow_definition(workflow_definition),
        "current_definition_id": workflow.current_definition_id,
        "template_context_variables": workflow.template_context_variables,
        "call_disposition_codes": workflow.call_disposition_codes,
        "workflow_configurations": mask_workflow_configurations(
            workflow.workflow_configurations
        ),
    }


@router.post("/copilot/chat")
async def copilot_chat(
    request: CopilotChatRequest,
    user: UserModel = Depends(get_user),
) -> AgentCopilotResponse:
    """
    Process an interactive conversational Copilot turn to construct or refine a voice agent workflow.
    """
    return await process_copilot_turn(request=request, user=user)


@router.post("/{workflow_id}/copilot/chat")
async def in_canvas_copilot_chat(
    workflow_id: int,
    request: InCanvasCopilotRequest,
    user: UserModel = Depends(get_user),
) -> InCanvasCopilotResponse:
    """
    Process an In-Canvas Copilot turn using MCP tools to directly inspect, modify, or test the workflow canvas.
    """
    return await process_in_canvas_copilot_turn(
        workflow_id=workflow_id,
        request=request,
        user=user,
    )



@router.post("/create/template")
async def create_workflow_from_template(
    request: CreateWorkflowTemplateRequest,
    user: UserModel = Depends(require(Perm.WORKFLOWS_WRITE)),
) -> WorkflowResponse:
    """
    Create a new workflow from a natural language template request.

    This endpoint:
    1. Uses mps_service_key_client to call MPS workflow API
    2. Passes organization ID (authenticated mode) or created_by (OSS mode)
    3. Creates the workflow in the database

    Args:
        request: The template creation request with call_type, use_case, and activity_description
        user: The authenticated user

    Returns:
        The created workflow

    Raises:
        HTTPException: If MPS API call fails
    """
    try:
        # Check SaaS plan agent count limit
        from api.services.plan_service import plan_service
        can_create, err_msg = await plan_service.validate_can_create_workflow(
            user.selected_organization_id,
            is_superuser=getattr(user, "is_superuser", False),
        )
        if not can_create:
            raise HTTPException(status_code=403, detail=err_msg)
        # Call MPS API to generate workflow using the client
        if DEPLOYMENT_MODE == "oss":
            workflow_data = await mps_service_key_client.call_workflow_api(
                call_type=request.call_type.upper(),
                use_case=request.use_case,
                activity_description=request.activity_description,
                organization_id=user.selected_organization_id,
                created_by=str(user.provider_id),
            )
        else:
            if not user.selected_organization_id:
                raise HTTPException(status_code=400, detail="No organization selected")

        # Generate workflow directly using local LLM instead of external services.dograh.com
        workflow_data = await generate_workflow_from_template_llm(
            call_type=request.call_type,
            use_case=request.use_case,
            activity_description=request.activity_description,
            user=user,
        )

        # Create the workflow in our database
        # Regenerate trigger UUIDs to avoid conflicts with existing triggers
        workflow_def = regenerate_trigger_uuids(
            workflow_data.get("workflow_definition", {})
        )

        trigger_paths = extract_trigger_paths(workflow_def) if workflow_def else []
        if trigger_paths:
            try:
                await db_client.assert_trigger_paths_available(
                    trigger_paths=trigger_paths,
                )
            except TriggerPathConflictError as e:
                raise HTTPException(status_code=409, detail=str(e))

        workflow = await db_client.create_workflow(
            name=workflow_data.get("name", f"{request.use_case} - {request.call_type}"),
            workflow_definition=workflow_def,
            user_id=user.id,
            organization_id=user.selected_organization_id,
            created_via="template",
        )

        await capture_tenant_event(
            distinct_id=str(user.provider_id),
            event=PostHogEvent.WORKFLOW_CREATED,
            organization_id=user.selected_organization_id,
            properties={
                "workflow_uuid": workflow.workflow_uuid,
                "workflow_name": workflow.name,
                "source": "template",
                "call_type": request.call_type,
                "use_case": request.use_case,
            },
        )

        if trigger_paths:
            await db_client.sync_triggers_for_workflow(
                workflow_id=workflow.id,
                organization_id=user.selected_organization_id,
                trigger_paths=trigger_paths,
            )

        return {
            "id": workflow.id,
            "name": workflow.name,
            "status": workflow.status,
            "created_at": workflow.created_at,
            "workflow_definition": mask_workflow_definition(workflow_def),
            "current_definition_id": workflow.current_definition_id,
            "template_context_variables": workflow.template_context_variables,
            "call_disposition_codes": workflow.call_disposition_codes,
            "workflow_configurations": mask_workflow_configurations(
                workflow.workflow_configurations
            ),
        }

    except HTTPException:
        raise
    except RequestError as e:
        logger.error(f"MPS API connection error: {e}")
        raise HTTPException(
            status_code=503,
            detail=(
                "Building a workflow from a use-case description requires the Dograh "
                "cloud service (Model Proxy Service), which could not be reached. "
                "Please check your network connectivity and the MPS_API_URL "
                "configuration, or build the workflow manually or with the Dograh SDK."
            ),
        )
    except HTTPStatusError as e:
        logger.error(f"MPS API error: {e}")
        raise HTTPException(
            status_code=e.response.status_code if hasattr(e, "response") else 500,
            detail=str(e),
        )
    except Exception as e:
        logger.error(f"Unexpected error creating workflow from template: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"An unexpected error occurred: {e!s}",
        )


class WorkflowSummaryResponse(BaseModel):
    id: int
    name: str


@router.get("/count")
async def get_workflow_count(
    user: UserModel = Depends(require(Perm.WORKFLOWS_READ)),
) -> WorkflowCountResponse:
    """Get workflow counts for the authenticated user's organization.

    This is a lightweight endpoint for checking if the user has workflows,
    useful for redirect logic without fetching full workflow data.
    """
    if not user.selected_organization_id:
        return WorkflowCountResponse(total=0, active=0, archived=0)

    counts = await db_client.get_workflow_counts(
        organization_id=user.selected_organization_id
    )

    return WorkflowCountResponse(
        total=counts["total"],
        active=counts["active"],
        archived=counts["archived"],
        uncategorized=counts["uncategorized"],
    )


def _validate_status_filter(status: str | None) -> list[str]:
    """Parse and validate a workflow ``status`` query filter.

    Accepts a single value or a comma-separated list. Returns the list of
    validated status values (empty when no filter was supplied). Any value
    outside the ``workflow_status`` enum raises 422 so the request fails as a
    clean client error instead of a 500 from the Postgres enum cast.
    """
    if status is None or status == "":
        return []
    allowed = {s.value for s in WorkflowStatus}
    requested = [s.strip() for s in status.split(",")]
    invalid = sorted({s for s in requested if s not in allowed})
    if invalid:
        invalid_display = ["<empty>" if s == "" else s for s in invalid]
        raise HTTPException(
            status_code=422,
            detail=(
                f"Invalid workflow status filter: {invalid_display}. "
                f"Allowed values: {sorted(allowed)}."
            ),
        )
    return requested


@router.get(
    "/fetch",
    **sdk_expose(
        method="list_workflows",
        description="List all workflows in the authenticated organization.",
    ),
)
async def get_workflows(
    user: UserModel = Depends(require(Perm.WORKFLOWS_READ)),
    status: str | None = Query(
        None,
        description="Filter by status - can be single value (active/archived) or comma-separated (active,archived)",
    ),
    admin_only: bool = Query(
        False,
        description="Filter to only return workflows created by platform or organization admins",
    ),
) -> list[WorkflowListResponse]:
    """Get all workflows for the authenticated user's organization.

    Returns a lightweight response with only essential fields for listing.
    Use GET /workflow/fetch/{workflow_id} to get full workflow details.
    """
    if not user.selected_organization_id:
        return []

    statuses = _validate_status_filter(status)
    if statuses:
        # Fetch workflows for each requested status and combine the results.
        all_workflows = []
        for status_value in statuses:
            all_workflows.extend(
                await db_client.get_all_workflows_for_listing(
                    organization_id=user.selected_organization_id,
                    status=status_value,
                    admin_only=bool(admin_only),
                    current_user_id=user.id,
                )
            )
        workflows = all_workflows
    else:
        # No status filter
        workflows = await db_client.get_all_workflows_for_listing(
            organization_id=user.selected_organization_id,
            status=None,
            admin_only=bool(admin_only),
            current_user_id=user.id,
        )

    return await _workflow_list_response(workflows, user)


@router.get("/listing")
async def list_agents(
    user: UserModel = Depends(require(Perm.WORKFLOWS_READ)),
    status: Literal["active", "archived"] = "active",
    folder_id: Annotated[int | None, Query(ge=1, le=2147483647)] = None,
    uncategorized: bool = False,
    page: Annotated[int, Query(ge=1, le=2147483647)] = 1,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    sort_by: Literal["created_at", "id", "name"] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
) -> list[WorkflowListResponse]:
    """List a page of agents within one section of the agent directory."""
    if folder_id is not None and uncategorized:
        raise HTTPException(status_code=422, detail="Choose a folder or uncategorized")
    workflows = await db_client.get_all_workflows_for_listing(
        organization_id=user.selected_organization_id,
        status=status,
        folder_id=folder_id,
        uncategorized=uncategorized,
        limit=limit,
        offset=(page - 1) * limit,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    return await _workflow_list_response(workflows, user)


async def _workflow_list_response(workflows, user: UserModel) -> list[WorkflowListResponse]:
    # Get run counts for all workflows in a single query
    workflow_ids = [workflow.id for workflow in workflows]
    run_counts = await db_client.get_workflow_run_counts(workflow_ids)

    return [
        WorkflowListResponse(
            id=workflow.id,
            name=workflow.name,
            status=workflow.status,
            created_at=workflow.created_at,
            total_runs=run_counts.get(workflow.id, 0),
            folder_id=workflow.folder_id,
            workflow_uuid=workflow.workflow_uuid,
            user_id=workflow.user_id,
            is_admin_created=(
                workflow.user_id is None
                or workflow.user_id == user.id
                or getattr(getattr(workflow, "user", None), "is_superuser", False)
            ),
        )
        for workflow in workflows
    ]


@router.get(
    "/fetch/{workflow_id}",
    **sdk_expose(
        method="get_workflow",
        description="Get a single workflow by ID (returns draft if one exists, else published).",
    ),
)
async def get_workflow(
    workflow_id: int,
    user: UserModel = Depends(require(Perm.WORKFLOWS_READ)),
) -> WorkflowResponse:
    """Get a single workflow by ID.

    If a draft version exists, returns the draft content for editing.
    Otherwise returns the published version's content.
    """
    workflow = await db_client.get_workflow(
        workflow_id, organization_id=user.selected_organization_id
    )
    if workflow is None:
        raise HTTPException(
            status_code=404, detail=f"Workflow with id {workflow_id} not found"
        )

    # Check for draft — editor should show draft content if it exists
    draft = await db_client.get_draft_version(workflow_id)

    if draft:
        workflow_def = draft.workflow_json
        workflow_configs = draft.workflow_configurations
        template_vars = draft.template_context_variables
    else:
        published = workflow.released_definition
        workflow_def = published.workflow_json
        workflow_configs = published.workflow_configurations
        template_vars = published.template_context_variables

    active_def = draft or workflow.released_definition
    created_via, builder_edited = await db_client.get_workflow_origin(
        workflow_id, organization_id=user.selected_organization_id
    )
    return {
        "id": workflow.id,
        "name": workflow.name,
        "status": workflow.status,
        "created_at": workflow.created_at,
        "workflow_definition": mask_workflow_definition(workflow_def),
        "current_definition_id": workflow.current_definition_id,
        "template_context_variables": template_vars,
        "call_disposition_codes": workflow.call_disposition_codes,
        "workflow_configurations": mask_workflow_configurations(workflow_configs),
        "version_number": active_def.version_number if active_def else None,
        "version_status": active_def.status if active_def else None,
        "workflow_uuid": workflow.workflow_uuid,
        "created_via": created_via,
        "builder_edited": builder_edited,
    }


@router.post("/{workflow_id}/prompt-preview", response_model=PromptPreviewResponse)
async def preview_workflow_prompts(
    workflow_id: int,
    request: PromptPreviewRequest,
    user: UserModel = Depends(require(Perm.WORKFLOWS_READ)),
    context: AuthContext = Depends(get_auth_context),
):
    workflow = await db_client.get_workflow(
        workflow_id, organization_id=user.selected_organization_id
    )
    if workflow is None:
        raise HTTPException(status_code=404, detail="Workflow not found")
    definition = (
        await db_client.get_draft_version(workflow_id) or workflow.released_definition
    )
    values, gathered = request.sample_values, None
    if request.sample_run_id is not None:
        # A real call's variables are rendered into the preview.
        ensure_permission(context, Perm.CALLS_CONTENT_READ)
        run = await db_client.get_workflow_run(
            request.sample_run_id, organization_id=user.selected_organization_id
        )
        if run is None or run.workflow_id != workflow_id:
            raise HTTPException(status_code=404, detail="Workflow run not found")
        values, gathered = run_template_context(run), run.gathered_context or {}
    try:
        return await build_prompt_preview(
            definition=definition,
            organization_id=user.selected_organization_id,
            config=request.prompt_variables,
            sample_values=values,
            gathered_values=gathered,
            workflow_definition=request.workflow_definition,
        )
    except PromptPreviewGraphError as error:
        raise HTTPException(
            status_code=422,
            detail="Complete the workflow graph before previewing prompts",
        ) from error


@router.post("/{workflow_id}/prompt-replay", response_model=PromptReplayResponse)
async def replay_workflow_prompts(
    workflow_id: int,
    request: PromptReplayRequest,
    user: UserModel = Depends(require(Perm.WORKFLOWS_READ, Perm.CALLS_CONTENT_READ)),
):
    from api.services.workflow.prompt_replay import compare_recent_prompts

    workflow = await db_client.get_workflow(
        workflow_id, organization_id=user.selected_organization_id
    )
    if workflow is None:
        raise HTTPException(status_code=404, detail="Workflow not found")
    definition = (
        await db_client.get_draft_version(workflow_id) or workflow.released_definition
    )
    try:
        return await compare_recent_prompts(
            organization_id=user.selected_organization_id,
            workflow_id=workflow_id,
            definition=definition,
            config=request.prompt_variables,
            limit=request.limit,
            max_turns=request.max_turns,
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


class WorkflowVersionSummaryResponse(BaseModel):
    id: int
    version_number: int | None
    status: str
    published_at: datetime | None


@router.get("/{workflow_id}/version-summaries")
async def get_workflow_version_summaries(
    workflow_id: int, user: UserModel = Depends(require(Perm.WORKFLOWS_READ))
) -> list[WorkflowVersionSummaryResponse]:
    workflow_name = await db_client.get_workflow_name(
        workflow_id, organization_id=user.selected_organization_id
    )
    if workflow_name is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    return await db_client.get_workflow_version_summaries(
        workflow_id, user.selected_organization_id
    )


@router.get("/{workflow_id}/versions")
async def get_workflow_versions(
    workflow_id: int,
    limit: int | None = Query(None, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user: UserModel = Depends(require(Perm.WORKFLOWS_READ)),
    version_number: Annotated[int | None, Query(ge=1)] = None,
    status: Literal["draft", "published", "archived"] | None = None,
) -> list[WorkflowVersionResponse]:
    """List versions for a workflow, newest first.

    Pass `limit`/`offset` to page through long histories. With no `limit`,
    returns every version (legacy behavior). Filter by `version_number` to
    open an exact version, or by `status=published` for the latest release.
    """
    workflow = await db_client.get_workflow(
        workflow_id, organization_id=user.selected_organization_id
    )
    if workflow is None:
        raise HTTPException(
            status_code=404, detail=f"Workflow with id {workflow_id} not found"
        )

    versions = await db_client.get_workflow_versions(
        workflow_id,
        limit=limit,
        offset=offset,
        version_number=version_number,
        status=status,
    )
    return [
        WorkflowVersionResponse(
            id=v.id,
            version_number=v.version_number,
            status=v.status,
            created_at=v.created_at,
            published_at=v.published_at,
            version_name=(v.extra_metadata or {}).get("version_name"),
            change_description=(v.extra_metadata or {}).get("change_description"),
            workflow_json=mask_workflow_definition(v.workflow_json),
            workflow_configurations=mask_workflow_configurations(
                v.workflow_configurations
            ),
            template_context_variables=v.template_context_variables,
        )
        for v in versions
        if v.version_number is not None
    ]


@router.patch("/{workflow_id}/versions/{definition_id}/metadata")
async def update_workflow_version_metadata(
    workflow_id: int,
    definition_id: int,
    request: UpdateWorkflowVersionMetadataRequest,
    user: Annotated[UserModel, Depends(require(Perm.WORKFLOWS_WRITE))],
) -> WorkflowVersionMetadataResponse:
    """Edit release notes on a published or archived version without republishing."""
    version = await db_client.update_workflow_version_metadata(
        workflow_id=workflow_id,
        definition_id=definition_id,
        organization_id=user.selected_organization_id,
        updates=request.model_dump(exclude_unset=True),
    )
    if version is None:
        raise HTTPException(status_code=404, detail="Published version not found")
    metadata = version.extra_metadata or {}
    return WorkflowVersionMetadataResponse(
        id=version.id,
        version_name=metadata.get("version_name"),
        change_description=metadata.get("change_description"),
    )


@router.post("/{workflow_id}/publish")
async def publish_workflow(
    workflow_id: int,
    request: PublishWorkflowRequest | None = None,
    user: UserModel = Depends(require(Perm.WORKFLOWS_PUBLISH)),
    background_tasks: BackgroundTasks = None,
):
    """Publish the current draft version of a workflow.

    Drafts are allowed to be incomplete (so the editor can save mid-edit),
    but a published version is what runtime executes — so this is the gate
    where the full DTO + graph + trigger-conflict checks must pass.
    """
    workflow = await db_client.get_workflow(
        workflow_id, organization_id=user.selected_organization_id
    )
    if workflow is None:
        raise HTTPException(
            status_code=404, detail=f"Workflow with id {workflow_id} not found"
        )

    draft = await db_client.get_draft_version(workflow_id)
    if draft is None:
        raise HTTPException(status_code=400, detail="No draft to publish")

    model_override = (draft.workflow_configurations or {}).get(
        "model_configuration_override"
    )
    if model_override is not None:
        from api.services.configuration.model_connections import (
            resolve_model_configuration,
        )

        await resolve_model_configuration(
            user.selected_organization_id, workflow_override=model_override
        )

    errors = await _validate_workflow_definition(
        draft.workflow_json,
        organization_id=user.selected_organization_id,
        exclude_workflow_id=workflow_id,
    )
    if errors:
        raise _validation_errors_http_exception(errors)

    try:
        published = await db_client.publish_workflow_draft(
            workflow_id,
            version_name=request.version_name if request else None,
            change_description=request.change_description if request else None,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    created_via, builder_edited = await db_client.get_workflow_origin(
        workflow.id, organization_id=user.selected_organization_id
    )
    await capture_tenant_event(
        distinct_id=str(user.provider_id),
        event=PostHogEvent.WORKFLOW_PUBLISHED,
        organization_id=user.selected_organization_id,
        properties={
            "workflow_uuid": workflow.workflow_uuid,
            "version_number": published.version_number,
            "workflow_origin": created_via,
            "builder_edited": builder_edited,
        },
    )

    if background_tasks is not None:
        background_tasks.add_task(
            prewarm_published_prompts,
            organization_id=user.selected_organization_id,
            workflow_id=workflow_id,
            definition=published,
        )

    return {
        "id": published.id,
        "version_number": published.version_number,
        "status": published.status,
        "published_at": published.published_at,
        "version_name": (published.extra_metadata or {}).get("version_name"),
        "change_description": (published.extra_metadata or {}).get(
            "change_description"
        ),
    }


@router.post("/{workflow_id}/create-draft")
async def create_workflow_draft(
    workflow_id: int,
    user: UserModel = Depends(require(Perm.WORKFLOWS_WRITE)),
) -> WorkflowVersionResponse:
    """Create a draft version from the current published version.

    If a draft already exists, returns the existing draft.
    """
    workflow = await db_client.get_workflow(
        workflow_id, organization_id=user.selected_organization_id
    )
    if workflow is None:
        raise HTTPException(
            status_code=404, detail=f"Workflow with id {workflow_id} not found"
        )

    draft = await db_client.save_workflow_draft(workflow_id)
    return WorkflowVersionResponse(
        id=draft.id,
        version_number=draft.version_number,
        status=draft.status,
        created_at=draft.created_at,
        published_at=draft.published_at,
        version_name=(draft.extra_metadata or {}).get("version_name"),
        change_description=(draft.extra_metadata or {}).get("change_description"),
        workflow_json=mask_workflow_definition(draft.workflow_json),
        workflow_configurations=mask_workflow_configurations(
            draft.workflow_configurations
        ),
        template_context_variables=draft.template_context_variables,
    )


@router.get("/summary")
async def get_workflows_summary(
    user: UserModel = Depends(require(Perm.WORKFLOWS_READ)),
    status: str | None = Query(
        None,
        description="Filter by status (e.g. 'active' or 'archived'). Omit to return all.",
    ),
) -> list[WorkflowSummaryResponse]:
    """Get minimal workflow information (id and name only) for all workflows"""
    statuses = _validate_status_filter(status)
    if statuses:
        workflows = []
        for status_value in statuses:
            workflows.extend(
                await db_client.get_all_workflows(
                    organization_id=user.selected_organization_id,
                    status=status_value,
                )
            )
    else:
        workflows = await db_client.get_all_workflows(
            organization_id=user.selected_organization_id, status=None
        )
    return [
        WorkflowSummaryResponse(id=workflow.id, name=workflow.name)
        for workflow in workflows
    ]


@router.put("/{workflow_id}/status")
async def update_workflow_status(
    workflow_id: int,
    request: UpdateWorkflowStatusRequest,
    user: UserModel = Depends(require(Perm.WORKFLOWS_WRITE)),
) -> WorkflowResponse:
    """
    Update the status of a workflow (e.g., archive/unarchive).

    Args:
        workflow_id: The ID of the workflow to update
        request: The status update request

    Returns:
        The updated workflow
    """
    try:
        workflow = await db_client.update_workflow_status(
            workflow_id=workflow_id,
            status=request.status,
            organization_id=user.selected_organization_id,
        )
        run_count = await db_client.get_workflow_run_count(workflow.id)
        return {
            "id": workflow.id,
            "name": workflow.name,
            "status": workflow.status,
            "created_at": workflow.created_at,
            "workflow_definition": mask_workflow_definition(
                workflow.released_definition.workflow_json
            ),
            "current_definition_id": workflow.current_definition_id,
            "template_context_variables": workflow.template_context_variables,
            "call_disposition_codes": workflow.call_disposition_codes,
            "workflow_configurations": mask_workflow_configurations(
                workflow.workflow_configurations
            ),
            "total_runs": run_count,
        }
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.put("/{workflow_id}/folder")
async def move_workflow_to_folder(
    workflow_id: int,
    request: MoveWorkflowToFolderRequest,
    user: UserModel = Depends(require(Perm.WORKFLOWS_WRITE)),
) -> WorkflowListResponse:
    """Move a workflow into a folder, or to "Uncategorized" (folder_id=null).

    Validates that the target folder belongs to the caller's organization —
    the FK alone proves the folder exists, not that the caller may use it.
    """
    # Validate target folder ownership (tenant isolation) unless un-filing.
    if request.folder_id is not None:
        folder = await db_client.get_folder(
            request.folder_id, organization_id=user.selected_organization_id
        )
        if folder is None:
            raise HTTPException(
                status_code=404,
                detail=f"Folder with id {request.folder_id} not found",
            )

    try:
        workflow = await db_client.move_workflow_to_folder(
            workflow_id=workflow_id,
            folder_id=request.folder_id,
            organization_id=user.selected_organization_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    run_count = await db_client.get_workflow_run_count(workflow.id)
    return WorkflowListResponse(
        id=workflow.id,
        name=workflow.name,
        status=workflow.status,
        created_at=workflow.created_at,
        total_runs=run_count,
        folder_id=workflow.folder_id,
    )


@router.put(
    "/{workflow_id}",
    **sdk_expose(
        method="update_workflow",
        description="Update a workflow's name and/or definition. Saves as a new draft.",
    ),
)
async def update_workflow(
    workflow_id: int,
    request: UpdateWorkflowRequest,
    user: UserModel = Depends(require(Perm.WORKFLOWS_WRITE)),
) -> WorkflowResponse:
    """
    Update an existing workflow.

    Args:
        workflow_id: The ID of the workflow to update
        request: The update request containing the new name and workflow definition

    Returns:
        The updated workflow

    Raises:
        HTTPException: If the workflow is not found or if there's a database error
    """
    try:
        # Strip UI runtime-only fields (invalid, validationMessage, etc.) from
        # node.data / edge.data before anything touches the DB — the UI sends
        # nodes wholesale from the React Flow store, which carries those.
        workflow_definition = sanitize_workflow_definition(request.workflow_definition)
        # Mint trigger_path for any trigger node that ships without one. The
        # response echoes workflow_definition so the client picks up the new
        # UUID without a refetch.
        workflow_definition = ensure_trigger_paths(workflow_definition)
        trigger_path_issues = validate_trigger_paths(workflow_definition)
        if trigger_path_issues:
            raise _trigger_path_validation_http_exception(trigger_path_issues)
        instance_errors = _node_instance_validation_errors(workflow_definition)
        if instance_errors:
            raise _validation_errors_http_exception(instance_errors, status_code=409)
        transition_errors = _transition_tool_name_validation_errors(workflow_definition)
        if transition_errors:
            raise _validation_errors_http_exception(transition_errors, status_code=409)
        tool_name_errors = await validate_workflow_tool_name_collisions(
            workflow_definition,
            user.selected_organization_id,
        )
        if tool_name_errors:
            raise _validation_errors_http_exception(
                tool_name_errors,
                status_code=409,
            )
        jinja_errors = validate_workflow_jinja_templates(workflow_definition)
        if jinja_errors:
            raise _validation_errors_http_exception(
                jinja_errors,
                status_code=422,
            )
        if workflow_definition:
            existing_workflow = await db_client.get_workflow(
                workflow_id, organization_id=user.selected_organization_id
            )
            if existing_workflow:
                # Merge against what the user was editing (draft or published)
                existing_draft = await db_client.get_draft_version(workflow_id)
                existing_def = (
                    existing_draft.workflow_json
                    if existing_draft
                    else existing_workflow.released_definition.workflow_json
                )
                workflow_definition = merge_workflow_api_keys(
                    workflow_definition,
                    existing_def,
                )

        # exclude_unset keeps stored configs sparse: keys the request didn't
        # send stay absent so runtime defaults keep applying to them.
        workflow_configurations = (
            request.workflow_configurations.model_dump(mode="json", exclude_unset=True)
            if request.workflow_configurations is not None
            else None
        )
        try:
            workflow_configurations = await apply_external_pbx_mapping_policy(
                workflow_configurations,
                workflow_id=workflow_id,
                organization_id=user.selected_organization_id,
            )
        except WorkflowConfigurationNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ExternalPBXConfigurationDisabledError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if workflow_configurations:
            # Model settings live in the catalog. Old clients may still echo
            # the retired inline keys; they are dropped rather than re-imported.
            workflow_configurations.pop(
                WORKFLOW_MODEL_CONFIGURATION_V2_OVERRIDE_KEY, None
            )
            workflow_configurations.pop("model_overrides", None)
            if workflow_configurations.get("model_configuration_override") is not None:
                from api.services.configuration.model_connections import (
                    resolve_model_configuration,
                )

                await resolve_model_configuration(
                    user.selected_organization_id,
                    workflow_override=workflow_configurations[
                        "model_configuration_override"
                    ],
                )

        # Reject upfront if any new trigger path collides with another
        # workflow's trigger — keeps the workflow record from
        # being updated when the trigger sync would fail.
        if workflow_definition:
            new_trigger_paths = extract_trigger_paths(workflow_definition)
            if new_trigger_paths:
                try:
                    await db_client.assert_trigger_paths_available(
                        trigger_paths=new_trigger_paths,
                        exclude_workflow_id=workflow_id,
                    )
                except TriggerPathConflictError as e:
                    raise _trigger_conflict_http_exception(
                        workflow_definition, e.trigger_paths
                    )

        workflow = await db_client.update_workflow(
            workflow_id=workflow_id,
            name=request.name,
            workflow_definition=workflow_definition,
            template_context_variables=request.template_context_variables,
            workflow_configurations=workflow_configurations,
            organization_id=user.selected_organization_id,
        )

        # Sync agent triggers if workflow definition was updated
        if workflow_definition:
            trigger_paths = extract_trigger_paths(workflow_definition)
            await db_client.sync_triggers_for_workflow(
                workflow_id=workflow.id,
                organization_id=user.selected_organization_id,
                trigger_paths=trigger_paths,
            )

        # Return draft content if one exists (save creates a draft)
        draft = await db_client.get_draft_version(workflow_id)
        if draft:
            workflow_def = draft.workflow_json
            workflow_configs = draft.workflow_configurations
            template_vars = draft.template_context_variables
        else:
            published = workflow.released_definition
            workflow_def = published.workflow_json
            workflow_configs = published.workflow_configurations
            template_vars = published.template_context_variables

        # Include version info from the active definition (draft or published)
        active_def = draft or workflow.released_definition
        return {
            "id": workflow.id,
            "name": workflow.name,
            "status": workflow.status,
            "created_at": workflow.created_at,
            "workflow_definition": mask_workflow_definition(workflow_def),
            "current_definition_id": workflow.current_definition_id,
            "template_context_variables": template_vars,
            "call_disposition_codes": workflow.call_disposition_codes,
            "workflow_configurations": mask_workflow_configurations(workflow_configs),
            "version_number": active_def.version_number if active_def else None,
            "version_status": active_def.status if active_def else None,
        }
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{workflow_id}/duplicate")
async def duplicate_workflow_endpoint(
    workflow_id: int,
    user: UserModel = Depends(require(Perm.WORKFLOWS_WRITE)),
) -> WorkflowResponse:
    """Duplicate a workflow including its definition, configuration, recordings, and triggers."""
    try:
        # Check SaaS plan agent count limit
        from api.services.plan_service import plan_service
        can_create, err_msg = await plan_service.validate_can_create_workflow(
            user.selected_organization_id,
            is_superuser=getattr(user, "is_superuser", False),
        )
        if not can_create:
            raise HTTPException(status_code=403, detail=err_msg)

        workflow = await duplicate_workflow(
            workflow_id=workflow_id,
            organization_id=user.selected_organization_id,
            user_id=user.id,
        )

        await capture_tenant_event(
            distinct_id=str(user.provider_id),
            event=PostHogEvent.WORKFLOW_DUPLICATED,
            organization_id=user.selected_organization_id,
            properties={
                "workflow_uuid": workflow.workflow_uuid,
                "workflow_name": workflow.name,
            },
        )

        return {
            "id": workflow.id,
            "name": workflow.name,
            "status": workflow.status,
            "created_at": workflow.created_at,
            "workflow_definition": mask_workflow_definition(
                workflow.released_definition.workflow_json
            ),
            "current_definition_id": workflow.current_definition_id,
            "template_context_variables": workflow.template_context_variables,
            "call_disposition_codes": workflow.call_disposition_codes,
            "workflow_configurations": mask_workflow_configurations(
                workflow.workflow_configurations
            ),
        }
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error(f"Error duplicating workflow {workflow_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{workflow_id}/runs")
async def create_workflow_run(
    workflow_id: int,
    request: CreateWorkflowRunRequest,
    user: UserModel = Depends(require(Perm.CALLS_CREATE)),
) -> CreateWorkflowRunResponse:
    """
    Create a new workflow run when the user decides to execute the workflow via chat or voice

    Args:
        workflow_id: The ID of the workflow to run
        request: The create workflow run request
        user: The user to create the workflow run for
    """
    workflow = await db_client.get_workflow(
        workflow_id, organization_id=user.selected_organization_id
    )
    if not workflow:
        raise HTTPException(status_code=404, detail="Workflow not found")

    run_inputs = await prepare_workflow_run_inputs(
        db_client,
        workflow,
        use_draft=True,
        include_template_context=True,
    )

    initial_context = dict(run_inputs.initial_context or {})
    call_type = CallType.OUTBOUND
    if request.mode == WorkflowRunMode.SMALLWEBRTC.value:
        configured_direction = initial_context.get("direction")
        normalized_direction = (
            configured_direction.strip().lower()
            if isinstance(configured_direction, str)
            else None
        )
        # Browser voice tests are inbound by default. A workflow author can set
        # the template-context variable `direction=outbound` to test that path.
        call_type = (
            CallType.OUTBOUND
            if normalized_direction == CallType.OUTBOUND.value
            else CallType.INBOUND
        )
        initial_context["direction"] = call_type.value

    run = await db_client.create_workflow_run(
        request.name,
        workflow_id,
        request.mode,
        user.id,
        call_type=call_type,
        organization_id=user.selected_organization_id,
        definition_id=run_inputs.definition_id,
        use_draft=run_inputs.use_draft,
        initial_context=initial_context,
    )
    return {
        "id": run.id,
        "workflow_id": run.workflow_id,
        "name": run.name,
        "mode": run.mode,
        "created_at": run.created_at,
        "definition_id": run.definition_id,
        "initial_context": run.initial_context,
        "gathered_context": run.gathered_context,
    }


@router.get("/{workflow_id}/runs/{run_id}")
async def get_workflow_run(
    workflow_id: int,
    run_id: int,
    user: UserModel = Depends(require(Perm.CALLS_READ)),
    context: AuthContext = Depends(get_auth_context),
) -> WorkflowRunResponseSchema:
    run = await db_client.get_workflow_run(
        run_id, organization_id=user.selected_organization_id
    )
    if not run:
        raise HTTPException(status_code=404, detail="Workflow run not found")

    public_access_token = run.public_access_token
    user_recording_url = get_recording_storage_key(run.extra, "user")
    bot_recording_url = get_recording_storage_key(run.extra, "bot")
    has_user_recording = has_recording_track(run.extra, "user")
    has_bot_recording = has_recording_track(run.extra, "bot")
    if (
        context.can_read_call_content
        and (
            run.transcript_url
            or run.recording_url
            or has_user_recording
            or has_bot_recording
        )
        and not public_access_token
    ):
        public_access_token = await db_client.ensure_public_access_token(run.id)

    payload = {
        "id": run.id,
        "workflow_id": run.workflow_id,
        "name": run.name,
        "mode": run.mode,
        "is_completed": run.is_completed,
        "transcript_url": run.transcript_url,
        "recording_url": run.recording_url,
        "user_recording_url": user_recording_url,
        "bot_recording_url": bot_recording_url,
        "transcript_public_url": artifact_url(public_access_token, "transcript"),
        "recording_public_url": artifact_url(public_access_token, "recording"),
        "user_recording_public_url": (
            artifact_url(public_access_token, "user_recording")
            if has_user_recording
            else None
        ),
        "bot_recording_public_url": (
            artifact_url(public_access_token, "bot_recording")
            if has_bot_recording
            else None
        ),
        "public_access_token": public_access_token,
        "cost_info": format_public_cost_info(
            run.cost_info, run.usage_info, mode=getattr(run, "mode", None)
        ),
        "usage_info": format_public_usage_info(run.usage_info),
        "created_at": run.created_at,
        "definition_id": run.definition_id,
        "initial_context": run.initial_context,
        "gathered_context": run.gathered_context,
        "call_type": run.call_type,
        "logs": run.logs,
        "annotations": run.annotations,
    }
    return redact_run(payload, context)


class WorkflowRunsResponse(BaseModel):
    runs: list[WorkflowRunResponseSchema]
    total_count: int
    page: int
    limit: int
    total_pages: int
    applied_filters: list[dict] | None = None


@router.get("/{workflow_id}/runs")
async def get_workflow_runs(
    workflow_id: int,
    page: int = Query(1, ge=1, description="Page number (starts from 1)"),
    limit: int = Query(50, ge=1, le=100, description="Number of items per page"),
    filters: str | None = Query(None, description="JSON-encoded filter criteria"),
    sort_by: str | None = Query(
        None, description="Field to sort by (e.g., 'duration', 'created_at')"
    ),
    sort_order: str | None = Query("desc", description="Sort order ('asc' or 'desc')"),
    user: UserModel = Depends(require(Perm.CALLS_READ)),
    context: AuthContext = Depends(get_auth_context),
) -> WorkflowRunsResponse:
    """
    Get workflow runs with optional filtering and sorting.

    Filters should be provided as a JSON-encoded array of filter criteria.
    Example: [{"attribute": "dateRange", "value": {"from": "2024-01-01", "to": "2024-01-31"}}]
    """
    offset = (page - 1) * limit

    # Parse filters if provided
    filter_criteria = []
    if filters:
        try:
            filter_criteria = json.loads(filters)
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="Invalid filter format")

        # Restrict allowed filter attributes for regular users
        allowed_attributes = {
            "dateRange",
            "dispositionCode",
            "duration",
            "status",
            "tokenUsage",
        }
        for filter_item in filter_criteria:
            attribute = filter_item.get("attribute")
            if attribute and attribute not in allowed_attributes:
                raise HTTPException(
                    status_code=403, detail=f"Invalid attribute '{attribute}'"
                )

    runs, total_count = await db_client.get_workflow_runs_by_workflow_id(
        workflow_id,
        organization_id=user.selected_organization_id,
        limit=limit,
        offset=offset,
        filters=filter_criteria if filter_criteria else None,
        sort_by=sort_by,
        sort_order=sort_order,
    )

    total_pages = (total_count + limit - 1) // limit

    return WorkflowRunsResponse(
        runs=redact_runs(runs, context),
        total_count=total_count,
        page=page,
        limit=limit,
        total_pages=total_pages,
        applied_filters=filter_criteria if filter_criteria else None,
    )


@router.get("/{workflow_id}/report")
async def download_workflow_report(
    workflow_id: int,
    user: UserModel = Depends(require(Perm.CALLS_CONTENT_READ)),
    start_date: datetime | None = Query(
        None, description="Filter runs created on or after this datetime (ISO 8601)"
    ),
    end_date: datetime | None = Query(
        None, description="Filter runs created on or before this datetime (ISO 8601)"
    ),
) -> StreamingResponse:
    """Download a CSV report of completed runs for a workflow."""
    workflow = await db_client.get_workflow(
        workflow_id, organization_id=user.selected_organization_id
    )
    if workflow is None:
        raise HTTPException(
            status_code=404, detail=f"Workflow with id {workflow_id} not found"
        )

    output, filename = await generate_workflow_report_csv(
        workflow_id, start_date=start_date, end_date=end_date
    )

    return StreamingResponse(
        output,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/templates")
async def get_workflow_templates() -> list[WorkflowTemplateResponse]:
    """
    Get all available workflow templates.

    Returns:
        List of workflow templates
    """
    template_client = WorkflowTemplateClient()
    templates = await template_client.get_all_workflow_templates()

    return [
        {
            "id": template.id,
            "template_name": template.template_name,
            "template_description": template.template_description,
            "template_json": template.template_json,
            "created_at": template.created_at,
        }
        for template in templates
    ]


@router.post("/templates/duplicate")
async def duplicate_workflow_template(
    request: DuplicateTemplateRequest,
    user: UserModel = Depends(require(Perm.WORKFLOWS_WRITE)),
) -> WorkflowResponse:
    """
    Duplicate a workflow template to create a new workflow for the user.

    Args:
        request: The duplicate template request
        user: The authenticated user

    Returns:
        The newly created workflow
    """
    template_client = WorkflowTemplateClient()
    template = await template_client.get_workflow_template(request.template_id)

    if not template:
        raise HTTPException(
            status_code=404,
            detail=f"Workflow template with id {request.template_id} not found",
        )

    # Create a new workflow from the template
    # Regenerate trigger UUIDs to avoid conflicts with existing triggers
    workflow_def = regenerate_trigger_uuids(template.template_json)

    trigger_paths = extract_trigger_paths(workflow_def) if workflow_def else []
    if trigger_paths:
        try:
            await db_client.assert_trigger_paths_available(
                trigger_paths=trigger_paths,
            )
        except TriggerPathConflictError as e:
            raise HTTPException(status_code=409, detail=str(e))

    workflow = await db_client.create_workflow(
        request.workflow_name,
        workflow_def,
        user.id,
        user.selected_organization_id,
        created_via="template",
    )

    if trigger_paths:
        await db_client.sync_triggers_for_workflow(
            workflow_id=workflow.id,
            organization_id=user.selected_organization_id,
            trigger_paths=trigger_paths,
        )

    return {
        "id": workflow.id,
        "name": workflow.name,
        "status": workflow.status,
        "created_at": workflow.created_at,
        "workflow_definition": mask_workflow_definition(workflow_def),
        "current_definition_id": workflow.current_definition_id,
        "template_context_variables": workflow.template_context_variables,
        "call_disposition_codes": workflow.call_disposition_codes,
        "workflow_configurations": mask_workflow_configurations(
            workflow.workflow_configurations
        ),
    }


# ---------------------------------------------------------------------------
# Ambient Noise Upload
# ---------------------------------------------------------------------------


class AmbientNoiseUploadRequest(BaseModel):
    workflow_id: int
    filename: str
    mime_type: str = "audio/wav"
    file_size: int = Field(..., gt=0, le=10_485_760, description="Max 10MB")


class AmbientNoiseUploadResponse(BaseModel):
    upload_url: str
    storage_key: str
    storage_backend: str


@router.post(
    "/ambient-noise/upload-url",
    response_model=AmbientNoiseUploadResponse,
    summary="Get a presigned URL to upload a custom ambient noise audio file",
)
async def get_ambient_noise_upload_url(
    request: AmbientNoiseUploadRequest,
    user=Depends(require(Perm.WORKFLOWS_WRITE)),
):
    """Generate a presigned PUT URL for uploading a custom ambient noise file."""
    # Verify user owns this workflow
    workflow = await db_client.get_workflow(
        request.workflow_id, organization_id=user.selected_organization_id
    )
    if not workflow:
        raise HTTPException(status_code=404, detail="Workflow not found")

    sanitized = re.sub(r"[^a-zA-Z0-9._-]", "_", request.filename)
    storage_key = (
        f"ambient-noise/{user.selected_organization_id}"
        f"/{request.workflow_id}/{uuid.uuid4()}_{sanitized}"
    )

    upload_url = await storage_fs.aget_presigned_put_url(
        file_path=storage_key,
        expiration=1800,
        content_type=request.mime_type,
        max_size=request.file_size,
    )
    if not upload_url:
        raise HTTPException(status_code=500, detail="Failed to generate upload URL")

    return AmbientNoiseUploadResponse(
        upload_url=upload_url,
        storage_key=storage_key,
        storage_backend=StorageBackend.get_current_backend().value,
    )


# ---------------------------------------------------------------------------
# Platform Built-in Agents (Templates) Management
# ---------------------------------------------------------------------------

WORKFLOW_BUILTIN_MIGRATION_STATEMENTS = [
    "ALTER TABLE workflows ADD COLUMN IF NOT EXISTS is_builtin BOOLEAN DEFAULT FALSE",
    "ALTER TABLE workflows ADD COLUMN IF NOT EXISTS builtin_category VARCHAR(64) DEFAULT 'Sales'",
    "ALTER TABLE workflows ADD COLUMN IF NOT EXISTS builtin_badge VARCHAR(64) DEFAULT 'Featured'",
    "ALTER TABLE workflows ADD COLUMN IF NOT EXISTS builtin_description TEXT DEFAULT ''",
    "ALTER TABLE workflows ADD COLUMN IF NOT EXISTS builtin_variables JSONB DEFAULT '[]'::jsonb",
    "ALTER TABLE workflows ADD COLUMN IF NOT EXISTS builtin_conversion_goal JSONB DEFAULT '{}'::jsonb",
    "ALTER TABLE workflows ADD COLUMN IF NOT EXISTS tested_by_admin BOOLEAN DEFAULT FALSE",
    "ALTER TABLE workflows ADD COLUMN IF NOT EXISTS tested_at TIMESTAMPTZ",
]

_MIGRATIONS_APPLIED = False


async def _ensure_builtin_columns():
    global _MIGRATIONS_APPLIED
    if _MIGRATIONS_APPLIED:
        return
    try:
        async with db_client.async_session() as session:
            for sql in WORKFLOW_BUILTIN_MIGRATION_STATEMENTS:
                try:
                    await session.execute(text(sql))
                except Exception as ex:
                    logger.debug(f"Workflow builtin column migration note: {ex}")
            await session.commit()
            _MIGRATIONS_APPLIED = True
    except Exception as e:
        logger.warning(f"Could not execute builtin workflow column migrations: {e}")


class PublishBuiltinAgentRequest(BaseModel):
    category: str = "Sales"
    badge: str = "Featured"
    description: str = ""
    variables: list[dict] = []
    conversion_goal: dict = {}
    confirm_tested: bool = True


class CreateBuiltinAgentRequest(BaseModel):
    name: str
    description: Optional[str] = ""
    category: Optional[str] = "Sales & Outreach"
    badge: Optional[str] = "Official Template"
    first_message: Optional[str] = ""
    system_prompt: Optional[str] = ""
    language: Optional[str] = "en-IN"
    voice_id: Optional[str] = "default"
    variables: list[dict] = []
    conversion_goal: dict = {}


class CreateCustomAgentFormRequest(BaseModel):
    name: str
    description: Optional[str] = ""
    category: Optional[str] = "Custom"
    badge: Optional[str] = "Custom Caller"
    first_message: Optional[str] = ""
    system_prompt: Optional[str] = ""
    language: Optional[str] = "en-IN"
    voice_id: Optional[str] = "default"
    call_forwarding_enabled: Optional[bool] = False
    forwarding_phone_number: Optional[str] = None
    forwarding_condition: Optional[str] = None
    calendar_booking_enabled: Optional[bool] = False
    calendar_url: Optional[str] = None
    variables: list[dict] = []
    conversion_goal: dict = {}
    base_template_id: Optional[int] = None


class ImportBuiltinAgentRequest(BaseModel):
    name: Optional[str] = None


def _format_agent_item(w: WorkflowModel) -> dict:
    definition = w.workflow_definition or {}
    if isinstance(definition, str):
        try:
            definition = json.loads(definition)
        except Exception:
            definition = {}
    nodes = definition.get("nodes", []) if isinstance(definition, dict) else []
    agent_data = {}
    for n in nodes:
        if isinstance(n, dict) and n.get("type") in ("agent", "startCall", "agentNode"):
            d = n.get("data", {})
            if isinstance(d, dict):
                agent_data = {
                    **d,
                    "first_message": d.get("first_message") or d.get("greeting") or "",
                    "system_prompt": d.get("system_prompt") or d.get("prompt") or "",
                }
            break

    raw_vars = w.builtin_variables or []
    if isinstance(raw_vars, str):
        try:
            raw_vars = json.loads(raw_vars)
        except Exception:
            raw_vars = []
    formatted_vars = []
    existing_keys = set()
    if isinstance(raw_vars, list):
        for v in raw_vars:
            if isinstance(v, dict):
                k = v.get("key") or v.get("name") or ""
                if k:
                    existing_keys.add(k)
                    formatted_vars.append({
                        "name": v.get("name") or k,
                        "key": k,
                        "label": v.get("label") or k.replace("_", " ").title(),
                        "type": v.get("type", "text"),
                        "placeholder": v.get("placeholder") or v.get("defaultValue") or "",
                    })
            elif isinstance(v, str) and v:
                existing_keys.add(v)
                formatted_vars.append({
                    "name": v,
                    "key": v,
                    "label": v.replace("_", " ").title(),
                    "type": "text",
                    "placeholder": "",
                })

    # Auto-discover any {{variable}} inside system_prompt and first_message if not already listed
    prompt_text = f"{agent_data.get('system_prompt', '')} {agent_data.get('first_message', '')}"
    for k in re.findall(r"\{\{([a-zA-Z0-9_]+)\}\}", prompt_text):
        if k not in existing_keys:
            existing_keys.add(k)
            formatted_vars.append({
                "name": k,
                "key": k,
                "label": k.replace("_", " ").title(),
                "type": "text",
                "placeholder": f"Enter {k.replace('_', ' ')}",
            })

    goal = w.builtin_conversion_goal or {}
    if isinstance(goal, str):
        try:
            goal = json.loads(goal)
        except Exception:
            goal = {"goal": goal}

    return {
        "id": w.id,
        "workflow_uuid": w.workflow_uuid,
        "name": w.name,
        "category": w.builtin_category or "Sales",
        "badge": w.builtin_badge or "Featured",
        "description": w.builtin_description or "",
        "is_default": bool(w.is_builtin),
        "is_builtin": bool(w.is_builtin),
        "variables": formatted_vars,
        "conversion_goal": goal,
        "tested_by_admin": bool(w.tested_by_admin),
        "tested_at": w.tested_at.isoformat() if w.tested_at else None,
        "call_type": agent_data.get("call_type", "outbound"),
        "language": agent_data.get("language", "en-IN"),
        "voice_id": agent_data.get("voice", "default"),
        "first_message": agent_data.get("first_message", ""),
        "system_prompt": agent_data.get("system_prompt", ""),
        "raw_prompt": agent_data.get("raw_prompt") or agent_data.get("system_prompt", ""),
        "call_forwarding_enabled": bool(agent_data.get("call_forwarding_enabled", False)),
        "forwarding_phone_number": agent_data.get("forwarding_phone_number", ""),
        "forwarding_condition": agent_data.get("forwarding_condition", ""),
        "calendar_booking_enabled": bool(agent_data.get("calendar_booking_enabled", False)),
        "calendar_url": agent_data.get("calendar_url", ""),
    }


@router.get("/builtin")
async def get_builtin_agents_catalog(
    limit: Optional[int] = Query(50),
):
    """
    Fetch all platform built-in AI callers created by administrators.
    Only returns agents where is_builtin == True and status is ACTIVE.
    """
    await _ensure_builtin_columns()
    async with db_client.async_session() as session:
        stmt = (
            select(WorkflowModel)
            .where(
                and_(
                    WorkflowModel.is_builtin == True,
                    WorkflowModel.status == WorkflowStatus.ACTIVE.value,
                )
            )
            .order_by(WorkflowModel.id.desc())
        )
        res = await session.execute(stmt)
        workflows = res.scalars().all()
        return [_format_agent_item(w) for w in workflows[:limit]]


@router.get("")
@router.get("/")
async def get_builtin_agents(
    is_default: Optional[bool] = Query(None),
    limit: Optional[int] = Query(50),
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
):
    """
    Fetch all platform built-in agents (templates) or user workflows.
    Publicly accessible for default agents (marketing landing page).
    If authenticated and is_default is not True, also includes user's workflows.
    """
    await _ensure_builtin_columns()
    async with db_client.async_session() as session:
        user = None
        if authorization or x_api_key:
            try:
                user = await get_user(authorization=authorization, x_api_key=x_api_key)
            except Exception:
                pass

        results = []
        if user and user.selected_organization_id and is_default is not True:
            org_workflows = await db_client.get_all_workflows_for_listing(
                organization_id=user.selected_organization_id, status=None
            )
            for w in org_workflows[:limit]:
                results.append(_format_agent_item(w))

        if is_default or not results:
            stmt = (
                select(WorkflowModel)
                .where(
                    and_(
                        WorkflowModel.is_builtin == True,
                        WorkflowModel.status == WorkflowStatus.ACTIVE.value,
                    )
                )
                .order_by(WorkflowModel.id.desc())
            )
            res = await session.execute(stmt)
            workflows = res.scalars().all()

            for w in workflows[:limit]:
                if not any(r["id"] == w.id for r in results):
                    results.append(_format_agent_item(w))

        return results


@router.post("/{workflow_id}/mark-tested")
async def mark_agent_tested(
    workflow_id: int,
    user: UserModel = Depends(get_user),
):
    """Mark an agent as tested by admin or creator."""
    await _ensure_builtin_columns()
    async with db_client.async_session() as session:
        stmt = select(WorkflowModel).where(WorkflowModel.id == workflow_id)
        res = await session.execute(stmt)
        workflow = res.scalar_one_or_none()
        if not workflow:
            raise HTTPException(status_code=404, detail="Agent not found")

        # Verify access
        if not user.is_superuser and workflow.organization_id != user.selected_organization_id:
            raise HTTPException(status_code=403, detail="Permission denied")

        workflow.tested_by_admin = True
        workflow.tested_at = datetime.now()
        await session.commit()
        return {"status": "success", "workflow_id": workflow_id, "tested": True}


@router.post("/{workflow_id}/publish-builtin")
async def publish_builtin_agent(
    workflow_id: int,
    request: PublishBuiltinAgentRequest,
    user: UserModel = Depends(get_superuser),
):
    """
    Publish an agent as a platform built-in agent (Superuser only).
    Enforces that the agent has been tested before being added to platform catalog.
    """
    await _ensure_builtin_columns()
    async with db_client.async_session() as session:
        stmt = select(WorkflowModel).where(WorkflowModel.id == workflow_id)
        res = await session.execute(stmt)
        workflow = res.scalar_one_or_none()
        if not workflow:
            raise HTTPException(status_code=404, detail="Agent not found")

        # Verify test requirement
        if not workflow.tested_by_admin and not request.confirm_tested:
            raise HTTPException(
                status_code=400,
                detail="Admin must test the agent before publishing it as a platform built-in agent.",
            )

        workflow.is_builtin = True
        workflow.status = WorkflowStatus.ACTIVE.value
        workflow.builtin_category = request.category or "Sales & Outreach"
        workflow.builtin_badge = request.badge or "Official Template"
        workflow.builtin_description = request.description or ""
        workflow.builtin_variables = request.variables or []
        workflow.builtin_conversion_goal = request.conversion_goal or {}
        workflow.tested_by_admin = True
        if not workflow.tested_at:
            workflow.tested_at = datetime.now()

        # Ensure released definition exists and is current
        if not workflow.released_definition_id:
            def_stmt = (
                select(WorkflowDefinitionModel)
                .where(WorkflowDefinitionModel.workflow_id == workflow.id)
                .order_by(WorkflowDefinitionModel.id.desc())
            )
            def_res = await session.execute(def_stmt)
            existing_def = def_res.scalars().first()
            if existing_def:
                await session.execute(
                    update(WorkflowDefinitionModel)
                    .where(
                        WorkflowDefinitionModel.workflow_id == workflow.id,
                        WorkflowDefinitionModel.id != existing_def.id,
                    )
                    .values(is_current=False)
                )
                workflow.released_definition_id = existing_def.id
                existing_def.is_current = True
                existing_def.status = "published"
                if not existing_def.published_at:
                    existing_def.published_at = datetime.now()
            else:
                await session.execute(
                    update(WorkflowDefinitionModel)
                    .where(WorkflowDefinitionModel.workflow_id == workflow.id)
                    .values(is_current=False)
                )
                wf_def_row = WorkflowDefinitionModel(
                    workflow_id=workflow.id,
                    workflow_json=workflow.workflow_definition or {},
                    is_current=True,
                    status="published",
                    version_number=1,
                    published_at=datetime.now(),
                    workflow_configurations=workflow.workflow_configurations or {},
                    template_context_variables=workflow.template_context_variables or {},
                )
                session.add(wf_def_row)
                await session.flush()
                workflow.released_definition_id = wf_def_row.id

        wf_name = workflow.name
        wf_id = workflow.id
        wf_cat = workflow.builtin_category

        await session.commit()
        return {
            "status": "success",
            "message": f"Agent '{wf_name}' published as platform built-in template.",
            "workflow_id": wf_id,
            "category": wf_cat,
        }


@router.delete("/{workflow_id}/unpublish-builtin")
async def unpublish_builtin_agent(
    workflow_id: int,
    user: UserModel = Depends(get_superuser),
):
    """Unpublish an agent from the platform built-in catalog (Superuser only)."""
    await _ensure_builtin_columns()
    async with db_client.async_session() as session:
        stmt = select(WorkflowModel).where(WorkflowModel.id == workflow_id)
        res = await session.execute(stmt)
        workflow = res.scalar_one_or_none()
        if not workflow:
            raise HTTPException(status_code=404, detail="Agent not found")

        wf_name = workflow.name
        workflow.is_builtin = False
        await session.commit()
        return {"status": "success", "message": f"Agent '{wf_name}' unpublished from built-in catalog."}


@router.post("/builtin")
@router.post("/builtin/create")
async def create_builtin_agent(
    request: CreateBuiltinAgentRequest,
    user: UserModel = Depends(get_superuser),
):
    """
    Directly create and publish a new platform built-in AI caller agent (Superuser only).
    """
    await _ensure_builtin_columns()
    async with db_client.async_session() as session:
        prompt = request.system_prompt or "You are a professional voice AI assistant. Speak politely and help the caller."
        greeting = request.first_message or ""
        nodes = [
            {
                "id": "start_1",
                "type": "startCall",
                "position": {"x": 250, "y": 150},
                "data": {
                    "name": request.name.strip(),
                    "prompt": prompt,
                    "greeting": greeting if greeting else None,
                    "greeting_type": "text" if greeting else None,
                    "allow_interrupt": True,
                    "is_start": True,
                    "wait_for_user_response": False if greeting else True,
                    "first_message": greeting,
                    "system_prompt": prompt,
                    "language": request.language or "en-IN",
                    "voice": request.voice_id or "default",
                    "call_type": "outbound",
                },
            }
        ]
        definition = {"nodes": nodes, "edges": []}

        new_workflow = WorkflowModel(
            name=request.name.strip(),
            workflow_uuid=str(uuid.uuid4()),
            user_id=user.id,
            organization_id=user.selected_organization_id or 1,
            status=WorkflowStatus.ACTIVE.value,
            workflow_definition=definition,
            is_builtin=True,
            builtin_category=request.category or "Sales & Outreach",
            builtin_badge=request.badge or "Official Template",
            builtin_description=request.description or "",
            builtin_variables=request.variables or [],
            builtin_conversion_goal=request.conversion_goal or {},
            tested_by_admin=True,
            tested_at=datetime.now(),
        )
        session.add(new_workflow)
        await session.flush()

        wf_def_row = WorkflowDefinitionModel(
            workflow_id=new_workflow.id,
            workflow_json=definition,
            is_current=True,
            status="published",
            version_number=1,
            published_at=datetime.now(),
            workflow_configurations={},
            template_context_variables={},
        )
        session.add(wf_def_row)
        await session.flush()
        new_workflow.released_definition_id = wf_def_row.id

        formatted_result = _format_agent_item(new_workflow)
        await session.commit()
        return formatted_result


@router.delete("/builtin/{workflow_id}")
async def delete_builtin_agent(
    workflow_id: int,
    user: UserModel = Depends(get_superuser),
):
    """Permanently delete or archive a built-in agent from the platform catalog (Superuser only)."""
    async with db_client.async_session() as session:
        wf = await session.get(WorkflowModel, workflow_id)
        if not wf:
            raise HTTPException(status_code=404, detail="Agent not found")

        # Check if there are associated call runs to prevent NOT NULL foreign key constraint errors
        runs_res = await session.execute(
            select(WorkflowRunModel.id).where(WorkflowRunModel.workflow_id == workflow_id).limit(1)
        )
        has_runs = runs_res.scalar_one_or_none() is not None

        if has_runs:
            # Soft delete from catalog so historical call logs are preserved
            wf.is_builtin = False
            wf.status = WorkflowStatus.DELETED.value
            await session.commit()
            return {"status": "success", "message": f"Agent #{workflow_id} unpublished and archived"}
        else:
            # Safe to hard delete definitions and workflow row
            await session.execute(
                delete(WorkflowDefinitionModel).where(WorkflowDefinitionModel.workflow_id == workflow_id)
            )
            await session.delete(wf)
            await session.commit()
            return {"status": "success", "message": f"Agent #{workflow_id} deleted"}


@router.post("/builtin/{workflow_id}/import")
async def import_builtin_agent(
    workflow_id: int,
    request: ImportBuiltinAgentRequest,
    user: UserModel = Depends(get_user),
):
    """
    Import/clone a platform built-in agent into the calling user's account.
    Creates an independent private copy owned by the user's organization.
    """
    await _ensure_builtin_columns()
    async with db_client.async_session() as session:
        stmt = select(WorkflowModel).where(
            and_(
                WorkflowModel.id == workflow_id,
                WorkflowModel.is_builtin == True,
            )
        )
        res = await session.execute(stmt)
        source = res.scalar_one_or_none()
        if not source:
            raise HTTPException(status_code=404, detail="Built-in agent not found")

        import copy

        source_name = source.name
        cloned_definition = copy.deepcopy(source.workflow_definition or {})
        for node in cloned_definition.get("nodes", []):
            if node.get("type") == "trigger":
                node.setdefault("data", {})["trigger_path"] = str(uuid.uuid4())

        new_name = request.name or f"{source_name} (My Copy)"
        # Inherit configurations, but strip publisher's hardcoded model_overrides
        # so the newly imported agent dynamically uses the importing user's own
        # configured models, voices, or master platform default providers
        imported_configs = copy.deepcopy(source.workflow_configurations or {})
        imported_configs.pop("model_overrides", None)

        new_workflow = WorkflowModel(
            name=new_name,
            workflow_uuid=str(uuid.uuid4()),
            user_id=user.id,
            organization_id=user.selected_organization_id,
            status=WorkflowStatus.ACTIVE.value,
            workflow_definition=cloned_definition,
            template_context_variables=copy.deepcopy(source.template_context_variables or {}),
            call_disposition_codes=copy.deepcopy(source.call_disposition_codes or {}),
            workflow_configurations=imported_configs,
            is_builtin=False,
        )
        session.add(new_workflow)
        await session.flush()

        new_def = WorkflowDefinitionModel(
            workflow_id=new_workflow.id,
            workflow_json=cloned_definition,
            template_context_variables=copy.deepcopy(source.template_context_variables or {}),
            workflow_configurations=imported_configs,
            is_current=True,
            status="published",
            version_number=1,
            published_at=datetime.now(),
        )
        session.add(new_def)
        await session.flush()
        new_workflow.released_definition_id = new_def.id
        new_id = new_workflow.id

        await session.commit()

        return {
            "status": "success",
            "message": f"Successfully imported '{source_name}' into your agents!",
            "workflow_id": new_id,
            "name": new_name,
        }


@router.get("/custom")
async def list_custom_agents(
    user: UserModel = Depends(get_user),
    limit: Optional[int] = Query(50),
):
    """
    Fetch all custom AI voice callers created by and owned by the calling user's organization.
    Does NOT return platform built-in templates.
    """
    await _ensure_builtin_columns()
    async with db_client.async_session() as session:
        org_id = user.selected_organization_id
        if not org_id:
            return []

        stmt = (
            select(WorkflowModel)
            .where(
                and_(
                    WorkflowModel.organization_id == org_id,
                    WorkflowModel.is_builtin == False,
                    WorkflowModel.status == WorkflowStatus.ACTIVE.value,
                )
            )
            .order_by(WorkflowModel.id.desc())
        )
        res = await session.execute(stmt)
        workflows = res.scalars().all()
        return [_format_agent_item(w) for w in workflows[:limit]]


@router.post("/custom")
@router.post("/custom/create")
async def create_custom_agent(
    request: CreateCustomAgentFormRequest,
    user: UserModel = Depends(get_user),
):
    """
    Create a custom AI voice caller for the user's organization using a simplified form-based interface.
    Automatically generates the underlying startCall node and workflow definition.
    """
    await _ensure_builtin_columns()
    org_id = user.selected_organization_id
    if not org_id:
        raise HTTPException(status_code=400, detail="User must have an active organization selected")

    async with db_client.async_session() as session:
        raw_prompt = request.system_prompt.strip() if request.system_prompt else "You are a courteous, professional AI voice caller representing your company."
        prompt_sections = [raw_prompt]

        if request.call_forwarding_enabled and request.forwarding_phone_number:
            condition = request.forwarding_condition.strip() if request.forwarding_condition else "When the customer requests to speak with a human agent, supervisor, or manager"
            prompt_sections.append(
                f"\n\n### CALL FORWARDING / TRANSFER INSTRUCTIONS:\n"
                f"- Trigger Condition: {condition}\n"
                f"- Action: Politely say 'I will transfer you right away to our team specialist. Please hold the line for just a moment.', then forward the call to {request.forwarding_phone_number}."
            )

        if request.calendar_booking_enabled:
            cal_url = (request.calendar_url or "").strip()
            cal_url_note = f"\n- External meeting booking link: {cal_url} (Only provide this link if the customer requests an external web link)." if cal_url else "\n- Native platform calendar is active. Do NOT ask the user to open any external website."
            prompt_sections.append(
                f"\n\n### NATIVE CALENDAR & APPOINTMENT INSTRUCTIONS (STRICT ANTI-HALLUCINATION RULES):\n"
                f"- You have direct access to native platform calendar tools: 'check_available_slots', 'book_appointment', and 'lookup_appointment'.\n"
                f"- When a customer wants to check open slots: call 'check_available_slots(date)'.\n"
                f"- When a customer wants to book/schedule: confirm preferred date, time, name and phone, then call 'book_appointment'.\n"
                f"- When a customer says they already booked or asks for status: ALWAYS call 'lookup_appointment' first with their phone number or name. NEVER claim they have a confirmed booking without looking it up!\n"
                f"- If 'lookup_appointment' finds no booking, tell the customer truthfully and offer to schedule one.\n"
                f"- NEVER claim an appointment is booked or confirmed until 'book_appointment' returns success.\n"
                f"- NEVER pretend to send WhatsApp/SMS confirmations. Share the confirmed booking ID directly in conversation."
                f"{cal_url_note}"
            )

        compiled_system_prompt = "\n".join(prompt_sections)
        greeting = request.first_message.strip() if request.first_message else None

        node_data = {
            "name": request.name.strip(),
            "prompt": compiled_system_prompt,
            "greeting": greeting,
            "greeting_type": "text" if greeting else None,
            "allow_interrupt": True,
            "is_start": True,
            "wait_for_user_response": False if greeting else True,
            "first_message": greeting or "",
            "system_prompt": compiled_system_prompt,
            "raw_prompt": raw_prompt,
            "language": request.language or "en-IN",
            "voice": request.voice_id or "default",
            "call_type": "outbound",
            "call_forwarding_enabled": request.call_forwarding_enabled or False,
            "forwarding_phone_number": request.forwarding_phone_number or "",
            "forwarding_condition": request.forwarding_condition or "",
            "calendar_booking_enabled": request.calendar_booking_enabled or False,
            "calendar_url": request.calendar_url or "",
        }

        nodes = [
            {
                "id": "start_1",
                "type": "startCall",
                "position": {"x": 250, "y": 150},
                "data": node_data,
            }
        ]
        definition = {"nodes": nodes, "edges": []}

        new_workflow = WorkflowModel(
            name=request.name.strip(),
            workflow_uuid=str(uuid.uuid4()),
            user_id=user.id,
            organization_id=org_id,
            status=WorkflowStatus.ACTIVE.value,
            workflow_definition=definition,
            is_builtin=False,
            builtin_category=request.category or "Custom",
            builtin_badge=request.badge or "Custom Caller",
            builtin_description=request.description or "",
            builtin_variables=request.variables or [],
            builtin_conversion_goal=request.conversion_goal or {},
            tested_by_admin=False,
        )
        session.add(new_workflow)
        await session.flush()

        wf_def_row = WorkflowDefinitionModel(
            workflow_id=new_workflow.id,
            workflow_json=definition,
            is_current=True,
            status="published",
            version_number=1,
            published_at=datetime.now(),
            workflow_configurations={},
            template_context_variables={},
        )
        session.add(wf_def_row)
        await session.flush()
        new_workflow.released_definition_id = wf_def_row.id

        formatted_result = _format_agent_item(new_workflow)
        await session.commit()
        return formatted_result


@router.put("/custom/{workflow_id}")
async def update_custom_agent(
    workflow_id: int,
    request: CreateCustomAgentFormRequest,
    user: UserModel = Depends(get_user),
):
    """
    Update an existing custom AI voice caller for the user's organization using form inputs.
    """
    await _ensure_builtin_columns()
    org_id = user.selected_organization_id
    if not org_id:
        raise HTTPException(status_code=400, detail="User must have an active organization selected")

    async with db_client.async_session() as session:
        stmt = (
            select(WorkflowModel)
            .options(selectinload(WorkflowModel.released_definition))
            .where(
                and_(
                    WorkflowModel.id == workflow_id,
                    WorkflowModel.organization_id == org_id,
                    WorkflowModel.is_builtin == False,
                )
            )
        )
        res = await session.execute(stmt)
        workflow = res.scalar_one_or_none()
        if not workflow:
            raise HTTPException(status_code=404, detail="Custom caller not found or permission denied")

        raw_prompt = request.system_prompt.strip() if request.system_prompt else "You are a courteous, professional AI voice caller representing your company."
        prompt_sections = [raw_prompt]

        if request.call_forwarding_enabled and request.forwarding_phone_number:
            condition = request.forwarding_condition.strip() if request.forwarding_condition else "When the customer requests to speak with a human agent, supervisor, or manager"
            prompt_sections.append(
                f"\n\n### CALL FORWARDING / TRANSFER INSTRUCTIONS:\n"
                f"- Trigger Condition: {condition}\n"
                f"- Action: Politely say 'I will transfer you right away to our team specialist. Please hold the line for just a moment.', then forward the call to {request.forwarding_phone_number}."
            )

        if request.calendar_booking_enabled:
            cal_url = (request.calendar_url or "").strip()
            cal_url_note = f"\n- External meeting booking link: {cal_url} (Only provide this link if the customer requests an external web link)." if cal_url else "\n- Native platform calendar is active. Do NOT ask the user to open any external website."
            prompt_sections.append(
                f"\n\n### NATIVE CALENDAR & APPOINTMENT INSTRUCTIONS (STRICT ANTI-HALLUCINATION RULES):\n"
                f"- You have direct access to native platform calendar tools: 'check_available_slots', 'book_appointment', and 'lookup_appointment'.\n"
                f"- When a customer wants to check open slots: call 'check_available_slots(date)'.\n"
                f"- When a customer wants to book/schedule: confirm preferred date, time, name and phone, then call 'book_appointment'.\n"
                f"- When a customer says they already booked or asks for status: ALWAYS call 'lookup_appointment' first with their phone number or name. NEVER claim they have a confirmed booking without looking it up!\n"
                f"- If 'lookup_appointment' finds no booking, tell the customer truthfully and offer to schedule one.\n"
                f"- NEVER claim an appointment is booked or confirmed until 'book_appointment' returns success.\n"
                f"- NEVER pretend to send WhatsApp/SMS confirmations. Share the confirmed booking ID directly in conversation."
                f"{cal_url_note}"
            )

        compiled_system_prompt = "\n".join(prompt_sections)
        greeting = request.first_message.strip() if request.first_message else None

        node_data = {
            "name": request.name.strip(),
            "prompt": compiled_system_prompt,
            "greeting": greeting,
            "greeting_type": "text" if greeting else None,
            "allow_interrupt": True,
            "is_start": True,
            "wait_for_user_response": False if greeting else True,
            "first_message": greeting or "",
            "system_prompt": compiled_system_prompt,
            "raw_prompt": raw_prompt,
            "language": request.language or "en-IN",
            "voice": request.voice_id or "default",
            "call_type": "outbound",
            "call_forwarding_enabled": request.call_forwarding_enabled or False,
            "forwarding_phone_number": request.forwarding_phone_number or "",
            "forwarding_condition": request.forwarding_condition or "",
            "calendar_booking_enabled": request.calendar_booking_enabled or False,
            "calendar_url": request.calendar_url or "",
        }

        nodes = [
            {
                "id": "start_1",
                "type": "startCall",
                "position": {"x": 250, "y": 150},
                "data": node_data,
            }
        ]
        definition = {"nodes": nodes, "edges": []}

        workflow.name = request.name.strip()
        workflow.builtin_category = request.category or workflow.builtin_category or "Custom"
        workflow.builtin_badge = request.badge or workflow.builtin_badge or "Custom Caller"
        workflow.builtin_description = request.description or ""
        workflow.builtin_variables = request.variables or []
        workflow.builtin_conversion_goal = request.conversion_goal or {}
        workflow.workflow_definition = definition

        # Safely compute next version number without triggering lazy-load MissingGreenlet
        latest_ver_stmt = select(func.coalesce(func.max(WorkflowDefinitionModel.version_number), 0)).where(
            WorkflowDefinitionModel.workflow_id == workflow.id
        )
        ver_res = await session.execute(latest_ver_stmt)
        latest_version = ver_res.scalar() or 0
        next_version = latest_version + 1

        # Mark all previous definitions for this workflow as not current
        await session.execute(
            update(WorkflowDefinitionModel)
            .where(WorkflowDefinitionModel.workflow_id == workflow.id)
            .values(is_current=False)
        )

        wf_def_row = WorkflowDefinitionModel(
            workflow_id=workflow.id,
            workflow_json=definition,
            is_current=True,
            status="published",
            version_number=next_version,
            published_at=datetime.now(),
            workflow_configurations={},
            template_context_variables={},
        )
        session.add(wf_def_row)
        await session.flush()
        workflow.released_definition_id = wf_def_row.id

        formatted_result = _format_agent_item(workflow)
        await session.commit()
        return formatted_result


@router.delete("/custom/{workflow_id}")
async def delete_custom_agent(
    workflow_id: int,
    user: UserModel = Depends(get_user),
):
    """
    Delete or archive a custom caller owned by the user's organization.
    """
    org_id = user.selected_organization_id
    if not org_id:
        raise HTTPException(status_code=400, detail="User must have an active organization selected")

    async with db_client.async_session() as session:
        stmt = select(WorkflowModel).where(
            and_(
                WorkflowModel.id == workflow_id,
                WorkflowModel.organization_id == org_id,
                WorkflowModel.is_builtin == False,
            )
        )
        res = await session.execute(stmt)
        workflow = res.scalar_one_or_none()
        if not workflow:
            raise HTTPException(status_code=404, detail="Custom caller not found or permission denied")

        workflow.status = WorkflowStatus.ARCHIVED.value
        await session.commit()
        return {"status": "success", "message": f"Caller '{workflow.name}' archived."}


async def _seed_default_builtin_workflows(session):
    """Seed initial rich built-in agents into DB if catalog is empty."""
    default_templates = [
        {
            "name": "Real Estate Lead Qualification",
            "category": "Real Estate",
            "badge": "Most Popular",
            "description": "Connects with property inquiry leads, checks budget, preferred city, and schedules site tours.",
            "first_message": "Hello! Main {{company_name}} se baat kar rahi hoon regarding your recent property inquiry for {{project_name}}. Do you have 2 minutes to discuss?",
            "system_prompt": "Aap {{company_name}} ke courteous aur sharp property advisor hain. Aapka mission prospect se respectful and warm conversation karke unka requirement qualify karna hai: 1. Puraani inquiry confirm karein for {{project_name}} in {{preferred_city}}. 2. Unse unka budget range puchhein. 3. 2 BHK ya 3 BHK requirement check karein. 4. Free VIP site visit book karein.",
            "variables": [
                {"key": "company_name", "label": "Company Name", "defaultValue": "Apex Realty"},
                {"key": "project_name", "label": "Project Name", "defaultValue": "Skyline Residency"},
                {"key": "preferred_city", "label": "City / Location", "defaultValue": "Gurgaon"},
            ],
            "conversion_goal": {
                "type": "appointment_booked",
                "label": "Site Visit / Tour Scheduled",
                "conditionPrompt": "Customer agreed to schedule a property site visit or confirmed high intent to buy.",
            },
        },
        {
            "name": "Doctor Consultation Booking",
            "category": "Healthcare",
            "badge": "Verified",
            "description": "Confirms patient consultations, handles slot adjustments, and records clinic visit intent.",
            "first_message": "Namaste! Main {{clinic_name}} se bol rahi hoon regarding your appointment with {{doctor_name}}. Kya aap scheduled time par aa rahe hain?",
            "system_prompt": "Aap {{clinic_name}} ke patient coordinator hain. 1. Patient ki appointment confirm karein with {{doctor_name}}. 2. Agar reschedule karna chahein toh alternate morning/evening slot offer karein. 3. Past prescriptions laane ka reminder dein.",
            "variables": [
                {"key": "clinic_name", "label": "Clinic Name", "defaultValue": "City Care Clinic"},
                {"key": "doctor_name", "label": "Doctor Name", "defaultValue": "Dr. Sharma"},
            ],
            "conversion_goal": {
                "type": "appointment_booked",
                "label": "Consultation Confirmed",
                "conditionPrompt": "Patient confirmed their consultation attendance or confirmed rescheduled slot.",
            },
        },
        {
            "name": "E-Commerce COD Confirmation",
            "category": "E-Commerce",
            "badge": "High ROI",
            "description": "Verifies Cash on Delivery orders before shipping to reduce expensive courier RTO returns.",
            "first_message": "Namaste! Main {{store_name}} dispatch team se bol raha hoon to confirm your Cash on Delivery order for {{item_name}}. Kya aapka delivery address confirm karein?",
            "system_prompt": "Aap {{store_name}} ke dispatch security officer hain. 1. Customer se unka order confirm karein for {{item_name}}. 2. Delivery address aur pincode verify karein. 3. Cash ready rakhne ki request karein. 4. Cancellation chahein toh politely accept karein.",
            "variables": [
                {"key": "store_name", "label": "Store Name", "defaultValue": "SwiftStore"},
                {"key": "item_name", "label": "Ordered Product", "defaultValue": "Wireless Earbuds"},
            ],
            "conversion_goal": {
                "type": "interest_confirmed",
                "label": "Order Verified for Dispatch",
                "conditionPrompt": "Customer confirmed order details, delivery address, and verified cash payment readiness.",
            },
        },
        {
            "name": "Payment & EMI Follow-up",
            "category": "Finance",
            "badge": "Compliant",
            "description": "Polite and compliant automated reminder for overdue invoices or loan installments.",
            "first_message": "Hello! Main {{company_name}} accounts desk se call kar raha hoon regarding your upcoming installment due date. Have you already processed the payment?",
            "system_prompt": "Aap {{company_name}} ke respectful finance accounts officer hain. 1. Due date politely remind karein. 2. Agar payment ho gaya hai toh note karein. 3. Pending hai toh WhatsApp par instant payment link lene ka offer karein.",
            "variables": [
                {"key": "company_name", "label": "Company / Lender", "defaultValue": "Apex Capital"},
            ],
            "conversion_goal": {
                "type": "payment_promised",
                "label": "Payment Date Confirmed",
                "conditionPrompt": "Customer confirmed date of payment or agreed to receive instant UPI payment link.",
            },
        },
    ]

    for tmpl in default_templates:
        wf_def = {
            "nodes": [
                {
                    "id": "start_1",
                    "type": "startCall",
                    "data": {
                        "name": tmpl["name"],
                        "prompt": tmpl["system_prompt"],
                        "greeting": tmpl["first_message"],
                        "greeting_type": "text",
                        "allow_interrupt": True,
                        "is_start": True,
                        "wait_for_user_response": False,
                        "first_message": tmpl["first_message"],
                        "system_prompt": tmpl["system_prompt"],
                        "language": "en-IN",
                        "voice": "default",
                        "model": "gpt-4.1-mini",
                        "call_type": "outbound",
                    },
                    "position": {"x": 200, "y": 100},
                },
            ],
            "edges": [],
        }

        wf = WorkflowModel(
            name=tmpl["name"],
            workflow_uuid=str(uuid.uuid4()),
            status=WorkflowStatus.ACTIVE.value,
            workflow_definition=wf_def,
            is_builtin=True,
            builtin_category=tmpl["category"],
            builtin_badge=tmpl["badge"],
            builtin_description=tmpl["description"],
            builtin_variables=tmpl["variables"],
            builtin_conversion_goal=tmpl["conversion_goal"],
            tested_by_admin=True,
            tested_at=datetime.now(),
        )
        session.add(wf)
        await session.flush()

        wf_def_row = WorkflowDefinitionModel(
            workflow_id=wf.id,
            workflow_json=wf_def,
            is_current=True,
            status="published",
            version_number=1,
            published_at=datetime.now(),
        )
        session.add(wf_def_row)
        await session.flush()
        wf.released_definition_id = wf_def_row.id

    await session.commit()

