"""Coverage map for the lazy resolver: every transition and input shape is tested or excluded.

Each resolver transition names the covering unit test, grouped by test module. Every input
dimension value names a unit test, an external functional test, or an exclusion with a reason.
Adding a transition or dimension value without coverage breaks the meta-tests below.
"""

from pulp_rpm.tests.unit import (
    test_copy_config,
    test_depsolving,
    test_rich_dependencies,
    test_sql_utils,
)

UNIT_MODULES = {
    "test_depsolving": test_depsolving,
    "test_rich_dependencies": test_rich_dependencies,
    "test_sql_utils": test_sql_utils,
    "test_copy_config": test_copy_config,
}

# unit-test module: {transition id: covering test}
TRANSITIONS = {
    "test_copy_config": {
        "duplicate-source-merge": "test_entries_differing_only_in_selection_merge_into_one",
        "duplicate-source-reject": "test_a_source_paired_with_two_destinations_is_rejected",
    },
    "test_depsolving": {
        "lazy-completes": "test_lazy_loading_fetches_dependencies_on_demand",
        "lazy-parity-multilib": "test_lazy_matches_full_for_multilib_selections",
        "copy-all-skips-children": "test_copy_all_with_solving_skips_child_expansion",
        "empty-selection": "test_empty_selection_copies_nothing",
        "batch-provider-one-query": "test_batched_provider_lookup_answers_a_capability_batch_with_one_query",
        "batch-version-filter": "test_batched_provider_lookup_discards_packages_outside_the_version",
        "batch-path-provides": "test_batched_path_provider_uses_the_provides_arm",
        "path-single-scan": "test_path_providers_share_one_file_scan",
        "unit-cache": "test_provider_units_are_built_once",
        "installed-provider-picked": "test_lazy_prefers_installed_provider_for_a_missing_capability",
        "installed-provider-requires": "test_lazy_follows_requires_of_installed_providers",
        "installed-provider-queue": "test_installed_providers_queue_their_requires",
        "installed-filelist-retry": "test_lazy_retries_with_installed_filelists",
        "installed-filelist-retry-cap": "test_lazy_filelist_retry_falls_back_for_a_large_installed_closure",
        "file-provider": "test_lazy_loading_finds_file_providers",
        "name-groups": "test_name_groups_load_the_other_arches",
        "rich-operands": "test_lazy_fetches_every_operand_of_a_rich_dependency",
        "rich-accepted": "test_units_with_rich_dependencies_are_accepted_lazily",
        "rich-absent-operands": "test_rich_dependency_with_absent_operands_matches_full",
        "versioned-requires": "test_lazy_matches_full_for_versioned_requirements",
        "rpmlib-requires": "test_lazy_matches_full_for_rpmlib_requirements",
        "modules-artifacts": "test_lazy_module_selection_installs_its_artifacts",
        "module-dependency": "test_lazy_module_dependency_installs_the_other_module",
        "module-defaults": "test_module_defaults_link_to_their_module",
        "upgrade": "test_lazy_upgrade_matches_full",
        "budget-expansion": "test_cost_budget_falls_back_when_lazy_cannot_beat_the_full_load",
        "budget-cheap-closure": "test_cost_budget_keeps_a_cheap_lazy_closure",
        "budget-selection-load": "test_selection_load_budget_falls_back",
        "budget-installed-prefetch": "test_installed_prefetch_budget_falls_back",
        "budget-name-groups": "test_name_group_budget_falls_back",
        "cap-expanded": "test_lazy_expansion_budget_falls_back_to_full",
        "cap-installed": "test_lazy_installed_budget_falls_back_to_full",
        "cap-name-groups": "test_lazy_falls_back_past_the_name_group_cap",
        "cap-name-group-units": "test_lazy_falls_back_past_the_name_group_unit_cap",
        "cap-unresolved": "test_lazy_falls_back_with_too_many_unresolved_capabilities",
        "iteration-limit": "test_lazy_falls_back_past_the_iteration_limit",
        "unparseable-dependency": "test_unparseable_dependency_falls_back_to_full",
        "differential-pass": "test_lazy_resolution_is_checked_against_the_full_one",
        "differential-fail": "test_differential_check_fails_on_divergence",
        "debug-logs-opt-in": "test_solver_debug_data_is_opt_in",
        "index-once": "test_whatprovides_index_is_built_once_per_load_phase",
        "load-once": "test_repeated_repository_versions_load_once",
        "load-parameters": "test_solving_load_parameters_do_not_scale_with_repository_size",
        "selected-module-artifacts": "test_selected_module_artifacts_reads_only_the_selected_modules",
    },
    "test_rich_dependencies": {
        "arch-qualified": "test_capability_lookup_names",
    },
    "test_sql_utils": {
        "version-filter": "test_provider_lookups_are_filtered_to_the_version",
    },
}

TRANSITION_EXCLUSIONS = {
    "modular-upgrade": "upgrade is covered on packages and modular copies on the current stream; "
    "the combination has no dedicated test"
}

# dimension: value: ("module", "test") | ("external", description) | ("excluded", reason)
DIMENSIONS = {
    "selection": {
        "copy-all": ("test_depsolving", "test_copy_all_with_solving_skips_child_expansion"),
        "empty": ("test_depsolving", "test_empty_selection_copies_nothing"),
        "packages": ("test_depsolving", "test_lazy_loading_fetches_dependencies_on_demand"),
        "modules": ("test_depsolving", "test_lazy_module_selection_installs_its_artifacts"),
        "module-defaults": ("test_depsolving", "test_module_defaults_link_to_their_module"),
        "advisory-and-children": ("external", "functional test_advisory_copy_child_detection"),
        "groups-categories-environments": (
            "external",
            "functional copy tests cover child detection",
        ),
    },
    "destination": {
        "empty": ("test_depsolving", "test_lazy_loading_fetches_dependencies_on_demand"),
        "provides-a-capability": (
            "test_depsolving",
            "test_lazy_prefers_installed_provider_for_a_missing_capability",
        ),
        "owns-a-file-only": ("test_depsolving", "test_lazy_retries_with_installed_filelists"),
        "modular": ("test_depsolving", "test_lazy_module_dependency_installs_the_other_module"),
    },
    "capability": {
        "plain": ("test_depsolving", "test_lazy_loading_fetches_dependencies_on_demand"),
        "versioned": ("test_depsolving", "test_lazy_matches_full_for_versioned_requirements"),
        "rich": ("test_depsolving", "test_lazy_fetches_every_operand_of_a_rich_dependency"),
        "arch-qualified": ("test_rich_dependencies", "test_capability_lookup_names"),
        "path": ("test_depsolving", "test_lazy_loading_finds_file_providers"),
        "rpmlib": ("test_depsolving", "test_lazy_matches_full_for_rpmlib_requirements"),
        "unparseable": ("test_depsolving", "test_unparseable_dependency_falls_back_to_full"),
    },
    "architecture": {
        "native-or-noarch": ("test_depsolving", "test_lazy_loading_fetches_dependencies_on_demand"),
        "multilib-companion": ("test_depsolving", "test_lazy_matches_full_for_multilib_selections"),
        "non-native-provider": (
            "test_depsolving",
            "test_lazy_matches_full_for_non_native_dependency_providers",
        ),
    },
    "environment": {
        "lazy-default": ("test_depsolving", "test_lazy_loading_fetches_dependencies_on_demand"),
        "upgrade": ("test_depsolving", "test_lazy_upgrade_matches_full"),
        "differential-on": (
            "test_depsolving",
            "test_lazy_resolution_is_checked_against_the_full_one",
        ),
        "debug-logs": ("test_depsolving", "test_solver_debug_data_is_opt_in"),
        "domain-lookups": ("test_sql_utils", "test_provider_lookups_are_filtered_to_the_version"),
    },
    "config": {
        "single-source": ("test_depsolving", "test_lazy_loading_fetches_dependencies_on_demand"),
        "duplicate-source-merged": (
            "test_copy_config",
            "test_entries_differing_only_in_selection_merge_into_one",
        ),
        "duplicate-source-rejected": (
            "test_copy_config",
            "test_a_source_paired_with_two_destinations_is_rejected",
        ),
        "multi-source": ("external", "functional test_copy_multiple_sources_to_*"),
        "explicit-dest-base-version": (
            "external",
            "functional test_copy_multiple_sources_to_same_destination_base_version_*",
        ),
    },
    "scale": {
        "any-version-size": ("test_sql_utils", "test_provider_lookups_are_filtered_to_the_version")
    },
}

DIMENSION_EXCLUSIONS = {
    "multi-domain": "pulpcore DOMAIN_ENABLED defaults to false and Katello never sets it; the "
    "unscoped lookup filters _pulp_domain, so correctness follows from the domain "
    "column being consistent (verified on 79k rows)",
    "weak-dependencies": "recommends/suggests/supplements are converted by neither strategy; "
    "behaviour is unchanged from main",
    "modulemd-obsolete": "ModulemdObsolete is loaded by neither strategy",
    "module-profiles": "module profiles are used by neither strategy",
}


def test_every_transition_is_covered_or_excluded():
    """Each transition names an existing test, or is excluded with a reason."""
    missing = [
        f"{module}.{test}"
        for module, tests in TRANSITIONS.items()
        for test in tests.values()
        if not hasattr(UNIT_MODULES[module], test)
    ]
    assert not missing, f"transitions without a covering test: {missing}"
    covered = {tid for tests in TRANSITIONS.values() for tid in tests}
    assert not covered & set(TRANSITION_EXCLUSIONS), "a transition is both covered and excluded"
    assert all(TRANSITION_EXCLUSIONS.values())


def test_every_dimension_value_is_covered_or_excluded():
    """Each input-shape value names a test or an exclusion with a reason."""
    missing = []
    for dimension, values in DIMENSIONS.items():
        for value, coverage in values.items():
            kind, target = coverage
            if kind == "external":
                assert target
            elif kind == "excluded":
                assert target
            elif not hasattr(UNIT_MODULES.get(kind), target):
                missing.append(f"{dimension}.{value} -> {coverage}")
    assert not missing, f"dimension values without a covering test: {missing}"
    assert all(DIMENSION_EXCLUSIONS.values())
