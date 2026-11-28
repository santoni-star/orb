"""Check plugin: runs structural and behavioral validators on files."""

from __future__ import annotations

from typing import Any

from validators import (
    BehavioralValidator,
    RuleValidator,
    StructuralValidator,
    check_digits_0_to_9,
    check_display_element,
    check_non_empty,
    check_process_running,
    check_valid_html_structure,
)


class CheckPlugin:
    name = "check"
    provides = ["check"]
    requires = ["read"]

    def setup(self, ctx: Any) -> None:
        def check_html(
            path: str = "",
            rules: list[dict[str, Any]] | None = None,
            profile: str = "general",
            behavioral: bool = False,
            pid: int | str | None = None,
        ) -> dict[str, Any]:
            if profile == "process_running":
                target_pid = pid if pid is not None else path
                p_res = check_process_running(target_pid)
                all_results = [p_res]
                ok = p_res.ok
                failures = [r.detail for r in all_results if not r.ok]
                failed_rules = [r.failed_rule.to_dict() for r in all_results if not r.ok and r.failed_rule is not None]
                return {
                    "ok": ok,
                    "summary": p_res.detail if ok else "; ".join(failures),
                    "failed_rules": failed_rules,
                    "details": [{"name": r.name, "ok": r.ok, "detail": r.detail} for r in all_results],
                }
            target = ctx.resolve_path(path)
            if rules is not None:
                rv = RuleValidator(target, rules)
                ok, all_results = rv.validate()
            else:
                if profile == "calculator":
                    checks = [check_digits_0_to_9, check_display_element]
                    run_behavioral = True
                else:
                    checks = [check_non_empty, check_valid_html_structure]
                    run_behavioral = behavioral

                sv = StructuralValidator(target, checks=checks)
                s_ok, s_results = sv.validate()

                b_ok = True
                b_results = []
                if run_behavioral and s_ok:
                    bv = BehavioralValidator(target)
                    b_ok, b_results = bv.validate()

                all_results = s_results + b_results
                ok = s_ok and b_ok

            failures = [r.detail for r in all_results if not r.ok]
            failed_rules = [r.failed_rule.to_dict() for r in all_results if not r.ok and r.failed_rule is not None]
            summary = "усі перевірки зелені" if ok else "; ".join(failures)
            return {
                "ok": ok,
                "summary": summary,
                "failed_rules": failed_rules,
                "details": [{"name": r.name, "ok": r.ok, "detail": r.detail} for r in all_results],
            }

        ctx.services["check"] = check_html

    def teardown(self, ctx: Any) -> None:
        ctx.services.pop("check", None)
