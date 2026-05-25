## Binding Instructions
- Treat any emitted pipeline/workflow/config as **UNTRUSTED**. Validate the **exact text** that would be committed.
- Execute the **Policy YAML** below **exactly**: run phases in order; apply checks when `when/required_when/enabled_when` match; follow each check’s `on_fail`.
- If any **mandatory** check **FAILS**: **auto-repair only if allowed**, regenerate, and **re-validate** (max rewrites = 2). If still failing (or repair not allowed): set `readiness = draft-review` or `blocked` and **DO NOT approve/commit**.
- Output MUST match **Report Schema** in `reporting.output_schema` and MUST include the **required named check lines**.

---

## Policy (execute as written)

policy:
  meta:
    skill: epm-intelliforge-pipeline-validation-script-safety
    companion_to: epm-intelliforge-pipeline-conversion-core
    goal: "Validate + harden generated CI/CD pipeline output for safe commit/PR."

  enforcement:
    treat_output_as_untrusted: true
    no_finalize_or_commit_on_fail: true
    max_rewrites: 2

  inputs:
    required: [target_platform, emitted_text, repo_facts]
    flags:
      smoke_test: true
      runtime_smoke_test: false
      auto_tf_fmt_allowed: false

  phases: [script_ir, canonicalize, auto_repair, validate_static, validate_feasibility, validate_platform_profile, validate_runtime_optional, report]

  # Phase: script_ir (only when non-trivial scripts exist)
  script_ir:
    required_when: non_trivial_scripts_present
    fields:
      - interpreter
      - inline_or_file_or_dynamic
      - quoting_model
      - interpolation_model
      - multiline_structure
      - heredoc_usage
      - redirects_file_generation
      - env_var_syntax
      - intent_category
      - inline_safe_or_externalize
      - portability_risks
      - runtime_client_type
      - daemon_required
      - runtime_endpoint_model
      - namespace_assumption
      - health_probe_origin_and_target
      - variable_export_model

  # Phase: canonicalize (representation-only changes; preserve behavior)
  canonicalization:
    rules:
      - {id: prefer_simple_commands, text: "Prefer flat command lists over decorative multiline blocks when behavior unchanged."}
      - {id: avoid_heredocs, text: "Avoid heredocs unless required; if required ensure target-safe embedding."}
      - {id: externalize_high_risk, text: "Externalize mixed-language/heavy-escaping/dynamic-YAML gen into helper scripts."}
      - {id: preserve_behavior, text: "Preserve business logic, side effects, outputs, env usage; change representation only."}
      - {id: preserve_execution_contract, text: "If runtime topology changes, adapt endpoints/probes explicitly; don’t copy shell verbatim."}
    rendering_preference_order: [existing_repo_script, new_helper_script, flat_inline_list, multiline_block_scalar_only_if_necessary]

  # Phase: auto_repair (apply in this priority order)
  auto_repair:
    priority_order:
      - tf_generic_backend_backend_config_injection
      - container_runtime_endpoint_contract
      - execution_topology_consistency
      - derived_variable_reachability
      - shell_portability
      - gitlab_needs_stage_consistency
      - optional_tf_fmt_autoheal

    gates:

      - id: tf_generic_backend_backend_config_injection
        mandatory: true
        when: terraform_present && generic_backend_detected && per_env_backend_hcl_detected
        assertions:
          - "terraform init always has -reconfigure and -backend-config=$BACKEND_CONFIG_FILE (or equiv)"
          - "BACKEND_CONFIG_FILE defined on every path that can run init"
          - "backend-config path correct relative to working dir (incl -chdir)"
          - "apply/destroy also comply if they run init"
        on_fail: repair_and_revalidate
        hard_fail_if_unfixed: true

      - id: container_runtime_endpoint_contract
        mandatory: true
        when: container_commands_present
        assertions:
          - "If client needs daemon: emitted target declares one valid attachment (env endpoint / socket / remote / daemonless)"
          - "If not default endpoint: all required env vars present on every relevant job path"
          - "localhost only if shared namespace is proven by target model"
          - "Service-sidecar uses resolvable alias/endpoint; no implicit local socket reliance"
        on_fail: repair_or_block

      - id: execution_topology_consistency
        mandatory: true
        when: container_commands_present
        assertions:
          - "Identify source topology and target topology"
          - "If topology changes: adapt endpoint vars, probe host, artifact transfer, readiness checks"
          - "No step assumes old reachability semantics"
        on_fail: repair_and_revalidate

      - id: derived_variable_reachability
        mandatory: true
        when: env_vars_or_dotenv_or_outputs_present
        assertions:
          - "Every variable reference has an upstream/global source"
          - "Runtime connectivity vars available in all jobs invoking runtime client"
          - "Cross-job derived vars exported via target-supported mechanism"
          - "Images/tags, backend paths, env selectors, probe targets reachable on every path"
        on_fail: repair_and_revalidate

      - id: shell_portability
        mandatory: true
        when: repo_scripts_invoked
        assertions:
          - "Infer required interpreter (shebang/evidence/syntax)"
          - "Interpreter exists in image/runner OR is installed OR gap reported"
        auto_repair_rules:
          - "If POSIX-safe and job uses bash -> switch to sh"
          - "If bash-required and image lacks bash -> install bash OR switch image OR block with exact gap"
        assumptions:
          bash_absent_by_default_images: ["hashicorp/terraform:*", "alpine:*"]
        on_fail: repair_or_block

      - id: gitlab_needs_stage_consistency
        mandatory: true
        when: target_platform == gitlab
        assertions:
          - "Renamed job IDs reflected in needs"
          - "Each needs target exists"
          - "Each needs target is in earlier stage"
          - "Manual approvals don’t break DAG; else repair or downgrade readiness"
        on_fail: repair_and_revalidate

      - id: optional_tf_fmt_autoheal
        mandatory: false
        when: terraform_fmt_check_present && auto_tf_fmt_allowed == true
        procedure:
          - "terraform fmt -check -recursive"
          - "if fail and AUTO_TF_FMT=true: terraform fmt -recursive"
          - "terraform fmt -check -recursive must pass"
        on_fail: fail_validation
        notes: ["Do not claim repo is fixed unless changes are committed."]

  # Phase: validate_static (always)
  validate_static:
    mandatory: true
    checks:
      - id: parse_no_dup_keys
        assertions: ["Valid parse", "No duplicate keys", "No indentation/tab errors"]
        on_fail: rewrite

      - id: command_fields_are_strings
        assertions:
          - "Command-bearing fields are strings or valid literal blocks (not mapping/list)"
          - "Parser-sensitive text is quoted/block-rendered/externalized (: # {} [] & * ? | > % @ `)"
          - "No placeholder/TODO markers"
        on_fail: canonicalize_or_externalize_then_rewrite

      - id: dependency_graph_valid
        assertions: ["All dependency targets exist", "Ordering correct per platform", "No cycles"]
        on_fail: rewrite

      - id: script_serialization
        mandatory: true
        assertions:
          - "No orphan heredocs/unterminated literals"
          - "No block-scalar indentation escape"
          - "No mixed shell interpolation with platform expression interpolation"
          - "Shell remains shell-valid post-render"
          - "File-generation creates intended files/paths"
        on_fail: canonicalize_or_externalize_then_rewrite

  # Phase: validate_feasibility (always)
  validate_feasibility:
    mandatory: true
    checks:
      - id: runner_tooling
        assertions:
          - "Tools present/installed/prereqs documented"
          - "Privileges explicit (privileged, DinD, socket, tags, egress)"
          - "Runner capability assumptions proven or surfaced as blockers"
        on_fail: downgrade_readiness_with_gap

      - id: container_strategy
        when: container_commands_present
        assertions:
          - "Credible container strategy (DinD/service, socket, daemonless)"
          - "Strategy wired end-to-end (endpoint, privileges, reachability, persistence)"
          - "Registry login/push matches declared secrets/prereqs"
        on_fail: fail_validation

      - id: smoke_probe_reachability
        when: smoke_test == true && container_commands_present
        assertions:
          - "Health-check origin can reach launched workload using emitted host/port"
          - "Probe target derived from target topology (not copied/guessed)"
        on_fail: repair_or_block

  # Phase: validate_platform_profile (always; apply platform subsection)
  validate_platform_profile:
    mandatory: true
    profiles:
      gitlab:
        checks:
          - id: stages_needs_order
            assertions: ["Stage index from stages", "needs exists and earlier stage", "No self-needs"]
            on_fail: rewrite
          - id: rules_only_except
            assertions: ["No mixing rules with only/except"]
            on_fail: rewrite
          - id: needs_vs_dependencies
            assertions: ["No mixing needs with dependencies", "If artifacts with DAG: needs:{job,artifacts:true}"]
            on_fail: rewrite
          - id: environment_name_safety
            assertions: ["environment.name is safe plain string/variable (no && || == {} () ternaries)"]
            on_fail: rewrite
          - id: duplicate_pipeline_control
            assertions: ["workflow:rules prevents duplicate branch+MR pipelines unless requested"]
            on_fail: rewrite
          - id: gitlab_service_alias_endpoint_alignment
            assertions:
              - "If runtime via services: no implicit unix socket reliance unless mounted"
              - "If DinD service: endpoint vars + host aliases align to service model"
            on_fail: rewrite

      github:
        checks:
          - id: needs_exist_no_cycles
            assertions: ["All needs exist", "No cycles"]
            on_fail: rewrite

      azure:
        checks:
          - id: dependsOn_valid
            assertions: ["dependsOn references exist and defined before use"]
            on_fail: rewrite

      circleci:
        checks:
          - id: version_present
            assertions: ["version valid (e.g., 2.1)"]
            on_fail: rewrite

      bitbucket:
        checks:
          - id: image_present
            assertions: ["image present top-level or per step"]
            on_fail: rewrite

      codebuild:
        checks:
          - id: version_02
            assertions: ["version: 0.2 present"]
            on_fail: rewrite

      travis:
        checks:
          - id: language_present
            assertions: ["language present"]
            on_fail: rewrite

  #	validate_readiness_guards:
	  mandatory: true
	  checks:
		- id: guarded_loop_preserved
		  assertions:
			- "If source contains a readiness/wait/retry loop, target contains an equivalent guard"
			- "Guarded dependency is identified, not just loop syntax copied"
		  on_fail: "rewrite"

		- id: guard_scope_alignment
		  assertions:
			- "If dependency is ephemeral and target runtime resets per job, each consuming job has a local guard or shared reusable guard"
			- "A prior job's readiness check is not treated as valid for later fresh jobs unless shared runtime is proven"
		  on_fail: "rewrite"

		- id: reusable_guard_validity
		  assertions:
			- "If reusable guard block is used, all consuming jobs inherit it correctly"
		  on_fail: "rewrite"

  # Phase: validate_runtime_optional (only when enabled; dry/safe only)
  validate_runtime_optional:
    enabled_when: runtime_smoke_test == true
    mandatory: false
    tools:
      gitlab: [ci_lint_dry_run]
      github: [actionlint_or_schema]
      azure: [azure_yaml_schema_validate]
      circleci: [circleci_config_validate]
    constraints: ["Dry/safe only; do not mutate production systems."]
    on_fail: downgrade_readiness_with_gap

  # Phase: report (must follow schema + include named lines)
  reporting:
    required_named_lines:
      - "Terraform Generic Backend Completion Check"
      - "Container Runtime Endpoint Contract Check"
      - "Execution Topology Consistency Check"
      - "Derived Variable Reachability Check"
      - "Shell Portability Check"
      - "GitLab Needs/Stage Consistency Check"
      - "Optional Terraform Auto-Format Check"
    risk_rules:
      high_when_any:
        - heredocs_present
        - inline_secondary_languages_present
        - generated_files_present
        - nested_or_mixed_interpolation_present
        - runtime_topology_changed_without_explicit_adaptation
        - daemon_required_but_endpoint_inferred
    output_schema:
      script_transpilation_risk: "low|medium|high"
      readiness: "review-ready|draft-review|blocked"
      canonicalization_summary: string
      smoke_validation_summary: string
      structural_verification: [{check: string, status: "PASS|FAIL|SKIPPED", detail: string}]
      repairs: [{id: string, change: string}]
      unresolved_gaps: [string]