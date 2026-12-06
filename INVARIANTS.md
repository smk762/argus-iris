# Invariants

What must never happen in argus-iris, and the test that catches it. A change that breaks a row fails its test; read
this when one does, or when deciding where a new check belongs. CLAUDE.md keeps only what no check catches.

| Never | Enforced by |
|---|---|
| An agent container action without `IRIS_AGENT_TOKEN`, or on a container outside the agent's own `IRIS_AGENT_CONTAINERS` allowlist (or, where that host opted in, the `argus.iris.manage` label) | `tests/test_agent.py::test_container_actions_are_token_and_allowlist_gated`, `tests/test_agent.py::test_actions_disabled_without_token`, `tests/test_agent.py::test_manage_label_is_opt_in_per_agent` |
| A registered service sent an operator's `token_env` secret, or placed at the caller's host instead of its agent's | `tests/test_registry.py::test_operator_tokens_never_reach_a_registered_host`, `tests/test_registry.py::test_the_callers_host_is_never_used` |
| `serve` applying suite-file tokens other than the names the config gives | `tests/test_cli.py::test_serve_reads_only_its_token_names_from_the_suite_file` |
| A container label cortex's model refuses raising, or one bad label or health path taking the directory down | `tests/test_directory.py::test_a_container_with_a_refused_label_is_skipped_and_logged_once`, `tests/test_directory.py::test_one_malformed_health_path_does_not_stop_the_round` |
| A busy resident interrupted by an evict or a warm (it is a 409 that did nothing) | `tests/test_evict.py::test_busy_is_refused_and_nothing_is_done`, `tests/test_actions.py::test_warm_while_busy_is_a_409_that_did_nothing` |
| An eviction confirmed by the service's word instead of the GPU's NVML free memory | `tests/test_evict.py::test_unconfirmed_when_the_memory_stays` |
| Admission evicting a pinned, busy or leased resident, one of a higher class than the request, or the requesting tenant's own | `tests/test_admission.py::test_what_admission_never_evicts`, `tests/test_admission.py::test_a_resident_under_a_live_lease_is_not_evicted`, `tests/test_admission.py::test_a_resident_of_a_higher_class_is_not_evicted_for_a_lower_request`, `tests/test_admission.py::test_a_tenants_own_residents_are_never_evicted_for_its_lease` |
| A restart of a resident merely on the CPU, or a host-RAM restart of one that is pinned, busy or under a lease | `tests/test_policy.py::test_a_resident_on_the_cpu_is_never_restarted`, `tests/test_policy.py::test_host_ram_restart_waits_for_idle_and_spares_busy_leased_and_pinned` |
| A pin restore that evicts to make room, or runs while a lease is active or queued on the node | `tests/test_restore.py::test_waits_for_room_and_never_evicts_for_it`, `tests/test_restore.py::test_waits_while_a_lease_is_active_or_queued_on_the_node` |
| A report-only broker (`IRIS_REPORT_ONLY`) acting: an enforced rule, enforced admission, or a manual warm or evict | `tests/test_policy.py::test_report_only_unenforces_every_rule`, `tests/test_broker.py::test_report_only_forces_observe`, `tests/test_actions.py::test_report_only_refuses_manual_actions` |
| An external service freed without `evict_by: stop` | `tests/test_external.py::test_evict_is_refused_without_evict_by`, `tests/test_external.py::test_admission_stops_it_only_when_allowed` |
| An edit to `src/argus_iris/ui/vendor/dh/` | CI `dh-shared` (`sync-shared.mjs --check`) |
| The image running as root, or a broker compose file overriding its user (only the agent, which holds the Docker socket, sets `user: root`) | `tests/test_image.py::test_the_image_ends_on_a_non_root_user`, `tests/test_image.py::test_brokers_do_not_override_the_image_user`, `tests/test_image.py::test_only_the_agent_runs_as_root_and_it_holds_the_docker_socket` |
