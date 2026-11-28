from django.urls import path
from django.views.generic import RedirectView

from . import ui_views
from . import assessment_ui
from . import operations_ui

app_name = "ui"

urlpatterns = [
    path("", RedirectView.as_view(pattern_name="ui:assessment_inbox"), name="index"),
    path("assessments/", assessment_ui.inbox, name="assessment_inbox"),
    path("assessments/new/", assessment_ui.new, name="assessment_new"),
    path("assessments/<uuid:pk>/", operations_ui.workspace, name="assessment_detail"),
    path("assessments/<uuid:pk>/state/", operations_ui.case_state, name="case_state"),
    path("communications/<uuid:pk>/state/", operations_ui.communication_state, name="communication_state"),
    path("assessments/<uuid:pk>/incident-action/", operations_ui.incident_action, name="case_incident_action"),
    path("assessments/<uuid:pk>/transition/", operations_ui.case_transition, name="case_transition"),
    path("assessments/<uuid:pk>/rca.md", operations_ui.rca_export, name="case_rca_export"),
    path("assessments/<uuid:pk>/rca/step/", operations_ui.rca_step, name="case_rca_step"),
    path("assessments/<uuid:pk>/rca.pdf", operations_ui.rca_pdf, name="case_rca_pdf"),
    path("communications/<uuid:pk>/", operations_ui.communication_detail, name="communication_detail"),
    path("evidence/<uuid:pk>/", operations_ui.attachment, name="evidence_attachment"),
    path("engagements/<uuid:pk>/respond/", operations_ui.engagement_action, name="engagement_action"),
    path("remediations/<uuid:pk>/update/", operations_ui.remediation_action, name="remediation_action"),
    path("outbox/", operations_ui.outbox, name="local_outbox"),
    path("outbox/<uuid:pk>/message.eml", operations_ui.outbox_download, name="outbox_download"),
    path("automation/", operations_ui.configuration, name="operations_configuration"),
    path("reports/", operations_ui.reports, name="reports"),
    path("reports/data/", operations_ui.reports_data, name="reports_data"),
    path("cases/<uuid:pk>/", ui_views.case_detail, name="case_detail"),
    path("cases/<uuid:pk>/handoff/", ui_views.case_handoff, name="case_handoff"),
    path("incidents/", ui_views.incident_list, name="incident_list"),
    path("incidents/<uuid:pk>/", ui_views.incident_detail, name="incident_detail"),
    path("incidents/<uuid:pk>/annotate/", ui_views.annotate, name="annotate"),
    path("incidents/<uuid:pk>/rca.md", ui_views.rca, name="rca"),
    path("schedule/", ui_views.schedule, name="schedule"),
    path("timers/", ui_views.timers_view, name="timers"),
    path("mode/", ui_views.mode_view, name="mode"),
    path("schedule/shift/", ui_views.add_shift, name="add_shift"),
    path("checks/", ui_views.check_list, name="checks"),
    path("checks/run/", ui_views.run_check, name="run_check"),
    path("checks/<uuid:pk>/", ui_views.check_detail, name="check_detail"),
    path("webhooks/", ui_views.webhook_list, name="webhooks"),
    path("webhooks/add/", ui_views.add_subscription, name="add_subscription"),
    path("webhooks/<uuid:pk>/remove/", ui_views.remove_subscription, name="remove_subscription"),
    path("problems/", ui_views.problem_list, name="problems"),
    path("problems/create/", ui_views.problem_create, name="problem_create"),
    path("problems/<uuid:pk>/", ui_views.problem_detail, name="problem_detail"),
    path("problems/<uuid:pk>/note/", ui_views.problem_add_note, name="problem_add_note"),
    path("problems/<uuid:pk>/update/", ui_views.problem_update, name="problem_update"),
    path("links/add/", ui_views.link_add, name="link_add"),
    path("links/<uuid:link_id>/remove/", ui_views.link_remove, name="link_remove"),
    path("settings/", ui_views.settings_view, name="settings"),
    path("settings/rotate-keys/", ui_views.rotate_keys, name="rotate_keys"),
    path("settings/change-password/", ui_views.change_password, name="change_password"),
    path("settings/sign-out-everywhere/", ui_views.sign_out_everywhere, name="sign_out_everywhere"),
    path("environments/", ui_views.env_dashboard, name="environments"),
]
