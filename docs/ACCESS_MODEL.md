# Access model: audit and rollout

## Delivery boundaries

The December 2026 audit covers the backend controllers and frontend feature routes.
Projects and business tasks do not exist yet. Cross-organization workspaces are not
employee projects and must not be used as their replacement.

The requested migration is additive. Existing roles, assignments, attempts, department
trees and knowledge-base access rules remain compatible. A custom role must never be
converted into a legacy `admin`, `methodist` or `department_manager` identity.

The following inventory is a rollout checklist, **not a statement that every custom
permission below is already enforced**. The access catalog reports enforcement status;
unsupported permissions must not be assignable until their domain adapters exist.

## Functional areas found in the application

| Area | Read operations | Write operations | Additional critical authority / policy |
| --- | --- | --- | --- |
| Organization | Settings and subscription information | Change organization settings | Membership caps and commercial/security settings |
| Employees | Employee profiles and directories | Invite and update employees, imports | Block/delete employees; private self-profile operations |
| Departments | Tree, metadata and employee membership | Create/update structure | Membership management, head assignment, move/archive/delete |
| Roles | Role definitions, assignments and effective grants | Create/update definitions | Grant/revoke, delegation bounds; no self-escalation |
| Workspaces | Shared organization content | Create/update shared content | Cross-organization membership and invitation acceptance |
| Courses | Course lists and details | Create/update courses | Delete; content authorization and recipient authorization for assignment |
| Lessons | Lesson/version/material reads | Edit draft, blocks and attachments | Publish/delete, answer keys; assigned-version access |
| Assignments | Own and scoped employee assignments | Create assignments | Revoke; content-use and recipient permissions both required |
| Attempts and reviews | Own attempts, reviews | Own answers/completion/review submission | Reading another employee's answers or progress |
| Offline learning | Own eligible lesson packages | Own synchronized progress | Same assignment/version rules as online learning |
| Knowledge bases | Spaces, documents, files, graph and search | Edit documents/files and propose changes | Approval separate from editing; ACL/responsible management |
| Projects | Project directory, settings and membership | Project metadata, members and KB access levels | Project manager controls; project membership does not itself grant KB write |
| Project tasks | Project task list | Create, assign, status and due date | Managers assign; co-assignees share status, only assignee or manager may change it |
| Analytics | Own/scoped progress and dashboards | Administrative analytics operations | Export and other employees' progress |
| Audit | Scoped audit records | No ordinary user writes | Do not reveal unrelated targets or sensitive metadata |
| Notifications | Own notification inbox | Mark own notifications read | Organization notification templates and previews |
| Calendar | Own/attended events and allowed availability | Own/authorized events | Organizer management, RSVP, private details and system learning deadlines |
| Google integration | Own connection and sync status | Own connect/sync/disconnect | OAuth/account ownership; not generic organization-wide calendar access |
| AI | Own conversations, authorized retrieval | Authorized agent actions and edit proposals | Provider settings, logs, escalations, indexing and rollback |
| System | Health, version and public plans | Operational administration only | Public routes must remain distinct from tenant resources |

## Boundaries

- Organization: the authenticated organization is mandatory; caller-supplied tenant IDs
  never select authority.
- Department: direct membership and subtree permissions are different concepts. Multiple
  memberships must not duplicate employees, assignment recipients or notifications.
- Knowledge-base space: contains that space's documents, not other spaces.
- Department knowledge-base space: members of the department and of its sub-departments view it;
  writing still needs a rule, a responsible role or a custom grant. A project manager has the rights
  of a project responsible in the project space.
- Personal knowledge-base space: one per employee, its owner is the only source of rights. Admin
  rights, rules, responsible people, project membership and custom roles never reach another person's
  personal space; access management on it is rejected (409 `PERSONAL_SPACE`). The only administrator
  path is the audited Markdown export (`POST /kb/personal/export`, reason required, owner notified),
  which the AI agent cannot call. Pages leave a personal space only by transfer into a shared space.
- Organization knowledge-base space: holds organization-wide agent rules and skills; every member
  views it, administrators write it.
- Knowledge-base document: subtree inheritance follows current document ancestry;
  moving a document must re-evaluate access.
- Project: an independent tenant-owned resource with its own membership and KB space;
  project membership does not imply access to departments or other project spaces.
- Self/ownership: remains a domain invariant for private inboxes, personal calendars,
  attempts and external accounts.
- Cross-organization workspace sharing: remains an additional gate, not permission to
  read another tenant's private data.

`write` includes `read` for the same functional area and boundary. It must not implicitly
include approval, publishing, management, delegation, exporting or answer-key access.

## Compatibility and revocation

Legacy KB ACLs and responsible-user rules remain active during the migration. Removing
a custom binding cannot revoke an independent legacy ACL or another valid binding.
The effective custom-role list must identify its source; it is not a replacement for
all ownership and legacy domain policies.

Existing `department_id` clients require compatibility while multiple memberships are
introduced. User decisions for the first stage:

- Project support is implemented in the current stage. Cross-project task linking and
  richer task workflows are outside this delivery.
- Removing a department membership revokes unfinished assignments sourced exclusively
  from that department; completed learning remains in history.

The custom-role rollout must be verified domain by domain. A permission stored but
not checked by its API must not be advertised as working authorization. UI hiding is
not an authorization boundary; authenticated AI tools must use the same backend checks.

## Required verification matrix

For every newly enabled permission, verify list and detail, read and mutation, direct
API and AI, same-tenant and foreign-tenant targets, inherited and direct bindings,
immediate role edit/revocation, resource moves and archived resources. Membership caps
must be checked under concurrent additions, including legacy imports and invitations.

Use the isolated test Compose project. The integration fixtures run migrations and
truncate application tables; they must never target the local demonstration database
or a deployed environment.
# Stage-one tenant custom roles

`/api/v1/access/scopes` advertises the permission catalog. Only `kb.read`,
`kb.write`, `kb.approve`, and `kb.manage` are currently grantable and enforced;
all other entries are disabled and rejected on role mutation. Projects and
tasks are not part of this rollout. Fixed legacy roles and KB ACLs remain
compatible and custom membership never changes a user's legacy role.

Primary organization administrators alone may create/update/delete roles or
bindings through `/access/roles` and `/access/bindings`. Custom `roles.manage`
and delegation are intentionally unavailable, preventing self-increase and
unbounded edits of roles with existing bindings. `/access/effective` returns
the caller's dynamic grants, including their source user/department.

Bindings target a user or department and may be organization-wide or bounded
to a department subtree, KB space, or KB document subtree. Department subjects
inherit down the active membership tree; department boundaries resolve through
`KBSpace.department_id`. All referenced IDs must belong to the same tenant.
Extra department memberships are read dynamically. Custom `write` implies
`read` for the same boundary, but does not grant approval or management.
`approve` and `manage` remain distinct critical authorities. Legacy ACL levels
retain their hierarchical behavior. Existing KB `level` display fields
describe legacy levels and are not an exhaustive custom-capability report;
use effective grants for custom role administration. Space, document and tree responses
also include explicit `capabilities` (`read`, `write`, `approve`, `manage`) consumed by
the editor. Custom `manage` does not authorize modifying legacy ACLs or responsible
people: that would allow delegation beyond the role's independent permissions.

Department heads can browse their department subtree and its employee directory.
Membership mutations require the exact department head or an organization administrator.
`GET /me` reports `headed_departments` independently of legacy manager grants and of
the head's personal department memberships.

## Verified implementation and remaining work

The isolated regression selection passed 51 backend tests covering organization
structure, memberships, custom-role APIs, KB operations, learning and calendar.
Frontend type checking, production build and 29 focused tests passed. These checks
are targeted regression evidence, not full acceptance of the requested platform RBAC.

Still incomplete: custom scope adapters outside KB, constrained delegated role
administration, employee/department custom-role provenance cards, and comprehensive
assignment-origin tracking. Project membership, tasks and learning have their own
manager/member rules in this release rather than custom-role adapters. New migrations
have been exercised in the isolated test database; apply them to a target deployment
before using project APIs.

# Planning project tasks with the AI agent

On a project page the agent can turn requirements into a task proposal. It reads existing tasks and
members, checks ambiguity, duplicates and conflicting requirements, asks clarifying questions, and
proposes acceptance criteria, decomposition, dependencies and suitable project members. Skill and
availability recommendations depend on information available to the user; unknowns must be stated.

The `propose_project_tasks` tool persists a pending proposal without creating tasks. The confirmation
card shows the complete plan and suggested assignees. Approval creates all tasks and dependency links
in a single transaction, rechecks project management rights and active membership, and records a
rollback action. Rejection creates nothing and returns feedback to the agent. Dependency cycles and
references outside the project are rejected. Criteria and dependencies are returned by the task API.

Requires migration `0032` after `0031`. Existing tasks receive an empty criteria list. Semantic checks
of clarity and contradictions are model-assisted; they are recommendations rather than formal proof.

