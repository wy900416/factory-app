"""bpack CLI (`bp`): slim, deterministic behavior-verification entrypoint."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from bpack import __version__
from bpack.check import evaluate_check, load_actuals
from bpack.classify import load_change
from bpack.contracts import (
    build_contract_prompt,
    build_discover_prompt,
    check_contracts,
    create_feature,
    default_feature,
    feature_open_questions,
    init_workspace,
    load_contract,
    resolve_feature,
    trace_matrix,
)
from bpack.corpus import load_corpus
from bpack.coverage import evaluate_coverage
from bpack.discriminating import verify_discriminating
from bpack.discovery import discover_business_surface
from bpack.frozen import audit_suite_change, generate, load_suite, run_suite, strip_holdout_traces
from bpack.gate import run_gate
from bpack.protect import report as protection_report
from bpack.reconcile import collect_implementation_operations
from bpack.reconcile import reconcile as run_reconcile
from bpack.regen import build_regen_prompt, compare_implementations
from bpack.runner import ensure_contract_built
from bpack.test_adapter import mapped_test_behaviors, run_test_adapter, trace_verified_behaviors
from bpack.validate import load_yaml, validate


def _root(args) -> Path:
    return Path(getattr(args, "root", None) or ".").expanduser().resolve()


def _resolve(value: str | Path, root: Path) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else root / path


def _write(text: str, out: str | None, root: Path) -> None:
    if out:
        path = _resolve(out, root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        print(f"wrote {path}")
    else:
        sys.stdout.write(text)


def _feature_contract(feature_arg: str | None, root: Path):
    fdir = default_feature(root) if feature_arg is None else resolve_feature(root, feature_arg)
    contract = load_contract(root, fdir)
    if contract is None:
        raise ValueError(f"{fdir.name}: no behaviors.yaml/corpus.jsonl")
    if contract.errors:
        raise ValueError("; ".join(contract.errors))
    return fdir, contract


def _parse_json_arg(raw: str | None, *, label: str, expected_type: type):
    if raw is None:
        return None
    val = json.loads(raw)
    if not isinstance(val, expected_type):
        raise ValueError(f"{label} must be a JSON {expected_type.__name__}")
    return val


def cmd_init(args) -> int:
    res = init_workspace(_root(args), owner=args.owner)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"initialized {res['root']}")
    return 0


def cmd_new(args) -> int:
    fdir = create_feature(_root(args), args.title, owner=args.owner, slug_override=args.slug)
    if args.json:
        print(json.dumps({"feature": fdir.name, "path": str(fdir)}, ensure_ascii=False))
    else:
        print(f"created {fdir}")
    return 0


def cmd_check_contract(args) -> int:
    rep = check_contracts(_root(args), args.features)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        s = rep["summary"]
        print(f"checked {s['features']} feature(s): {s['errors']} error(s), {s['open_questions']} open question(s)")
        for feat in rep["features"]:
            for issue in feat["issues"]:
                print(f"{issue['level']}: {feat['feature']}: {issue['message']}", file=sys.stderr)
        for issue in rep.get("changes") or []:
            print(f"{issue['level']}: changes: {issue['message']}", file=sys.stderr)
    return 1 if rep["summary"]["errors"] else 0


def cmd_trace(args) -> int:
    root = _root(args)
    if args.feature and args.feature_opt and args.feature != args.feature_opt:
        raise ValueError(f"conflicting feature arguments: {args.feature!r} vs --feature {args.feature_opt!r}")
    selector = args.feature_opt or args.feature
    fdir = default_feature(root) if selector is None else resolve_feature(root, selector)
    mat = trace_matrix(root, fdir)
    if args.json:
        print(json.dumps(mat, ensure_ascii=False, indent=2))
    else:
        for rid, info in sorted(mat["requirements"].items()):
            print(f"{rid}: behaviors={info['behaviors']} traces={info['traces']}")
    return 0


def cmd_prompt(args) -> int:
    root = _root(args)
    if args.feature and args.feature_opt and args.feature != args.feature_opt:
        raise ValueError(f"conflicting feature arguments: {args.feature!r} vs --feature {args.feature_opt!r}")
    selector = args.feature_opt or args.feature
    if selector is None:
        feature_id = default_feature(root).name
    else:
        try:
            feature_id = resolve_feature(root, selector).name
        except Exception:  # noqa: BLE001 - allow prompt generation before directory exists
            feature_id = selector
    _write(build_contract_prompt(feature_id), args.out, root)
    return 0


def cmd_discover(args) -> int:
    root = _root(args)
    if args.json:
        surface = discover_business_surface(root, args.source)
        _write(json.dumps(surface.to_dict(), ensure_ascii=False, indent=2) + "\n", args.out, root)
        return 0
    _write(build_discover_prompt(args.feature, args.source, root=root), args.out, root)
    return 0


def cmd_check(args) -> int:
    root = _root(args)
    contract = None
    if not (args.boundary and args.pack and args.corpus):
        _, contract = _feature_contract(args.feature, root)
    boundary_path = _resolve(args.boundary, root) if args.boundary else contract.boundary_path
    pack_path = _resolve(args.pack, root) if args.pack else contract.path / "behaviors.yaml"
    corpus_path = _resolve(args.corpus, root) if args.corpus else contract.corpus_path
    source = args.source or (contract.source if contract else "")
    run_root = contract.resolve_run_root(root) if contract else root

    boundary = load_yaml(boundary_path)
    pack = load_yaml(pack_path)
    val_errors = validate(boundary, pack)
    if val_errors:
        raise ValueError("; ".join(val_errors))

    runner_cfg = (
        _parse_json_arg(args.runner_config_json, label="--runner-config-json", expected_type=dict)
        if args.runner_config_json is not None
        else (contract.runner_config() if contract else None)
    )
    interpreter = contract.interpreter if contract else None
    actuals = load_actuals(_resolve(args.actuals, root)) if args.actuals else None
    known = args.known_deviations
    if known is None and (root / "ledger/known-deviations.yaml").is_file():
        known = str(root / "ledger/known-deviations.yaml")

    resolved_source: Path | None = None
    if actuals is None and source:
        if contract is not None:
            resolved_source = ensure_contract_built(contract, root, override_source=args.source)
        else:
            resolved_source = _resolve(source, root)

    outcome = evaluate_check(
        boundary,
        pack,
        corpus_path,
        source=resolved_source,
        interpreter=interpreter,
        runner_config=runner_cfg or None,
        actuals=actuals,
        root=run_root,
        change_path=_resolve(args.change, root) if args.change else None,
        known_deviations_path=_resolve(known, root) if known else None,
        allow_proposed=args.allow_proposed,
        today=date.fromisoformat(args.today) if args.today else date.today(),
        trace_ids=args.trace,
        behaviors=args.behavior,
        limit=args.limit,
    )
    rendered = (
        json.dumps(outcome.report.to_dict(), ensure_ascii=False, indent=2) + "\n"
        if args.format == "json"
        else outcome.report.to_markdown()
    )
    _write(rendered, args.out, root)
    return outcome.report.exit_code


def cmd_reconcile(args) -> int:
    root = _root(args)
    _, contract = _feature_contract(args.feature, root)
    run_root = contract.resolve_run_root(root)
    source = args.source or contract.source
    has_trace_behs = bool(trace_verified_behaviors(contract.pack))
    if not source and has_trace_behs:
        raise ValueError("pass --source or declare `source:` in runner.yaml")
    source_path = (
        ensure_contract_built(contract, root, override_source=args.source)
        if source
        else run_root
    )
    boundary = contract.boundary
    pack = contract.pack
    traces = load_corpus(
        contract.corpus_path,
        boundary=boundary,
        pack=pack,
        check_paths=True,
        root=run_root,
        runner_config=contract.runner_config() or None,
    )
    runner_cfg = contract.runner_config()
    actual_commands = collect_implementation_operations(
        source_path,
        boundary,
        interpreter=contract.interpreter,
        runner_config=runner_cfg or None,
        declared_cli_commands=contract.implementation_commands,
        declared_routes=contract.implementation_routes,
        declared_topics=contract.implementation_topics,
        workspace_root=root,
        run_root=run_root,
    )
    rec = run_reconcile(
        boundary,
        pack,
        traces,
        actual_commands=actual_commands,
        runner_config=runner_cfg or None,
    )
    if args.format == "json":
        print(json.dumps({
            "ok": rec.ok(),
            "traces": len(traces),
            "errors": list(rec.errors),
            "warnings": list(rec.warnings),
        }, ensure_ascii=False, indent=2))
        return 0 if rec.ok() else 1
    for w in rec.warnings:
        print(f"warning: {w}")
    for e in rec.errors:
        print(f"error: {e}", file=sys.stderr)
    print(f"reconciled {len(traces)} trace(s): {len(rec.errors)} error(s), {len(rec.warnings)} warning(s)")
    return 0 if rec.ok() else 1


def cmd_check_discriminating(args) -> int:
    root = _root(args)
    fdir, contract = _feature_contract(args.feature, root)
    boundary = load_yaml(contract.boundary_path)
    pack = load_yaml(contract.path / "behaviors.yaml")
    run_root = contract.resolve_run_root(root)
    disc_errors = verify_discriminating(
        boundary,
        pack,
        contract.corpus_path,
        root=run_root,
        runner_config=contract.runner_config() or None,
        contract=contract,
        workspace_root=root,
    )
    if args.format == "json":
        print(json.dumps({
            "ok": not disc_errors,
            "feature": fdir.name,
            "errors": list(disc_errors),
        }, ensure_ascii=False, indent=2))
        return 0 if not disc_errors else 1
    for err in disc_errors:
        print(f"error: {err}", file=sys.stderr)
    print(f"discriminating {fdir.name}: {len(disc_errors)} error(s)")
    return 0 if not disc_errors else 1


def cmd_coverage(args) -> int:
    root = _root(args)
    selector = args.feature
    fdir = default_feature(root) if selector is None else resolve_feature(root, selector)
    surface_override = (
        _parse_json_arg(args.discovered_surface_json, label="--discovered-surface-json", expected_type=dict)
        if args.discovered_surface_json is not None
        else None
    )
    rep = evaluate_coverage(
        root,
        feature_id=fdir.name,
        source_override=args.source,
        required_frs=args.required_fr or (),
        discovered_surface_override=surface_override,
    )
    if args.format == "json":
        print(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2))
    else:
        sys.stdout.write(rep.to_markdown())
    return 0 if rep.gate_ok else 1


def cmd_test_adapter(args) -> int:
    root = _root(args)
    fdir, contract = _feature_contract(args.feature, root)
    rep = run_test_adapter(contract, root)
    if args.format == "json":
        print(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(f"test-adapter {fdir.name} ({rep.adapter}): {'PASS' if rep.ok else 'FAIL'} — {rep.detail}")
        if not rep.ok and rep.output_tail:
            print(rep.output_tail, file=sys.stderr)
    return 0 if rep.ok else 1


def cmd_freeze(args) -> int:
    root = _root(args)
    fdir, contract = _feature_contract(args.feature, root)
    oqs = feature_open_questions(fdir)
    if oqs:
        for oq in oqs:
            print(f"error: {oq['location']}: unresolved open question ({oq['id']}): {oq['question']}", file=sys.stderr)
        return 1

    holdout_out = _resolve(args.holdout_out, root) if args.holdout_out else None
    holdout_info = strip_holdout_traces(fdir, holdout_out, require_holdout=bool(args.require_holdout))
    if holdout_info["stripped_now"]:
        print(f"stripped {holdout_info['stripped_now']} holdout trace(s) to {holdout_info['holdout_out']}", file=sys.stderr)
        fdir, contract = _feature_contract(args.feature, root)

    out = _resolve(args.out, root) if args.out else contract.suite_path(root)
    if out is None:
        raise ValueError(f"{fdir.name}: cannot derive a suite path")
    frozen_root = (root / "tests" / "frozen").resolve()
    if out.resolve().parent == frozen_root and out.name != contract.suite_name:
        raise ValueError(f"suite directory {out.name!r} does not match {contract.suite_name!r}")

    boundary = load_yaml(contract.boundary_path)
    pack = load_yaml(contract.path / "behaviors.yaml")
    run_root = contract.resolve_run_root(root)
    if args.verify_discriminating:
        disc_errors = verify_discriminating(
            boundary,
            pack,
            contract.corpus_path,
            root=run_root,
            runner_config=contract.runner_config() or None,
            contract=contract,
            workspace_root=root,
        )
        if disc_errors:
            for err in disc_errors:
                print(f"error: {err}", file=sys.stderr)
            return 1

    generate(boundary, pack, contract.corpus_path, out, root=run_root)
    print(f"froze {contract.suite_name} at {out}")
    return 0


def cmd_run_frozen(args) -> int:
    root = _root(args)
    suite = load_suite(_resolve(args.suite, root))
    interpreter = _parse_json_arg(args.interpreter_json, label="--interpreter-json", expected_type=list)
    runner_cfg = _parse_json_arg(args.runner_config_json, label="--runner-config-json", expected_type=dict)
    res = run_suite(
        suite,
        _resolve(args.source, root),
        None if suite.requires else root,
        interpreter=interpreter,
        runner_config=runner_cfg,
    )
    for failure in res.failures:
        print(f"FAIL {failure.trace} {failure.behavior}: {failure.differences[0].detail}", file=sys.stderr)
    print(f"suite {res.suite}: {res.cases - len(res.failures)}/{res.cases} case(s) pass")
    return 0 if res.ok() else 1


def cmd_accept(args) -> int:
    root = _root(args)
    change = load_change(_resolve(args.change, root))
    if not change.approved:
        print(f"bp: change {change.change} is {change.status}, not accepted", file=sys.stderr)
        return 1
    old = load_suite(_resolve(args.old, root))
    new = load_suite(_resolve(args.new, root))
    res = audit_suite_change(old.path, new.path, change)
    for w in res.warnings:
        print(f"warning: {w}")
    for e in res.errors:
        print(f"error: {e}", file=sys.stderr)
    if res.errors:
        return 1
    print(f"accepted {change.change}: {old.suite_id} -> {new.suite_id}")
    return 0


def cmd_protect(args) -> int:
    rep = protection_report(
        _root(args),
        args.base,
        args.head,
        allow_inline_chg=bool(args.allow_inline_chg),
    )
    if args.format == "json":
        print(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(f"protect {rep.base[:12]}..{rep.head[:12]}: {'PASS' if rep.ok() else 'FAIL'}")
        for err in rep.errors:
            print(f"error: {err}", file=sys.stderr)
    return 0 if rep.ok() else 1


def cmd_gate(args) -> int:
    root = _root(args)
    rep = run_gate(
        root,
        base=args.base,
        head=args.head,
        allow_inline_chg=bool(args.allow_inline_chg),
        features=args.feature,
        holdout=args.holdout,
        checkout_head=args.checkout_head,
    )
    rendered = (
        json.dumps(rep.to_dict(), ensure_ascii=False, indent=2) + "\n"
        if args.format == "json"
        else rep.to_markdown()
    )
    _write(rendered, args.out, root)
    return rep.exit_code


def cmd_regen(args) -> int:
    root = _root(args)
    _, contract = _feature_contract(args.feature, root)
    prompt = build_regen_prompt(load_yaml(contract.boundary_path), contract.pack, str(contract.corpus_path))
    _write(prompt, args.out, root)
    return 0


def cmd_diff(args) -> int:
    root = _root(args)
    contract = None
    if args.suite:
        suite_path = _resolve(args.suite, root)
    else:
        _, contract = _feature_contract(args.feature, root)
        suite_path = contract.suite_path(root)
    suite = load_suite(suite_path)
    impls: dict[str, Path] = {}
    for pair in args.impl:
        name, sep, path = pair.partition("=")
        if not sep or not name or not path:
            raise ValueError(f"--impl expects NAME=PATH, got {pair!r}")
        impls[name] = _resolve(path, root)
    exec_root = contract.resolve_run_root(root) if contract else root
    rep = compare_implementations(
        suite,
        impls,
        root=None if suite.requires else exec_root,
        interpreter=contract.interpreter if contract else None,
        runner_config=contract.runner_config() if contract else None,
    )
    _write(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2) + "\n", args.out, root)
    return 1 if rep.divergences else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bp", description="bpack: behavior contract verifier")
    parser.add_argument("--version", action="version", version=f"bp {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="initialize minimal specs/systems/ workspace")
    p_init.add_argument("--root", default=".")
    p_init.add_argument("--owner", default="unassigned")
    p_init.add_argument("--json", action="store_true")
    p_init.set_defaults(func=cmd_init)

    p_new = sub.add_parser("new", help="create a new feature slice directory")
    p_new.add_argument("title")
    p_new.add_argument("--root", default=".")
    p_new.add_argument("--owner", default="unassigned")
    p_new.add_argument("--slug")
    p_new.add_argument("--json", action="store_true")
    p_new.set_defaults(func=cmd_new)

    p_cc = sub.add_parser("check-contract", help="validate feature contracts and open questions")
    p_cc.add_argument("features", nargs="*")
    p_cc.add_argument("--root", default=".")
    p_cc.add_argument("--json", action="store_true")
    p_cc.set_defaults(func=cmd_check_contract)

    p_tr = sub.add_parser("trace", help="show FR -> BEH -> TR mapping")
    p_tr.add_argument("feature", nargs="?")
    p_tr.add_argument("--feature", dest="feature_opt")
    p_tr.add_argument("--root", default=".")
    p_tr.add_argument("--json", action="store_true")
    p_tr.set_defaults(func=cmd_trace)

    p_pr = sub.add_parser("prompt", help="emit contract authoring prompt")
    p_pr.add_argument("feature", nargs="?")
    p_pr.add_argument("--feature", dest="feature_opt")
    p_pr.add_argument("--root", default=".")
    p_pr.add_argument("--out")
    p_pr.set_defaults(func=cmd_prompt)

    p_disc = sub.add_parser("discover", help="emit brownfield discovery prompt or surface JSON")
    p_disc.add_argument("--feature", required=False, default="001-baseline")
    p_disc.add_argument("--source")
    p_disc.add_argument("--root", default=".")
    p_disc.add_argument("--json", action="store_true", help="emit discovered BusinessSurface as JSON")
    p_disc.add_argument("--out")
    p_disc.set_defaults(func=cmd_discover)

    p_chk = sub.add_parser("check", help="run corpus traces against an implementation")
    p_chk.add_argument("--root", default=".")
    p_chk.add_argument("--feature")
    p_chk.add_argument("--boundary")
    p_chk.add_argument("--pack")
    p_chk.add_argument("--corpus")
    p_chk.add_argument("--source")
    p_chk.add_argument("--actuals")
    p_chk.add_argument("--change")
    p_chk.add_argument("--known-deviations")
    p_chk.add_argument("--allow-proposed", action="store_true")
    p_chk.add_argument("--today")
    p_chk.add_argument("--runner-config-json")
    p_chk.add_argument("--format", choices=["json", "markdown"], default="json")
    p_chk.add_argument("--out")
    p_chk.add_argument("--trace", action="append", default=[])
    p_chk.add_argument("--behavior", action="append", default=[])
    p_chk.add_argument("--limit", type=int)
    p_chk.set_defaults(func=cmd_check)

    p_rec = sub.add_parser("reconcile", help="reconcile boundary against implementation & corpus")
    p_rec.add_argument("--root", default=".")
    p_rec.add_argument("--feature")
    p_rec.add_argument("--source")
    p_rec.add_argument("--format", choices=["text", "json"], default="text")
    p_rec.set_defaults(func=cmd_reconcile)

    p_disc_chk = sub.add_parser("check-discriminating", help="verify public traces kill trivial stubs")
    p_disc_chk.add_argument("--root", default=".")
    p_disc_chk.add_argument("--feature")
    p_disc_chk.add_argument("--format", choices=["text", "json"], default="text")
    p_disc_chk.set_defaults(func=cmd_check_discriminating)

    p_cov = sub.add_parser("coverage", help="evaluate business behavior coverage completeness")
    p_cov.add_argument("--root", default=".")
    p_cov.add_argument("--feature")
    p_cov.add_argument("--source")
    p_cov.add_argument("--required-fr", action="append", default=[])
    p_cov.add_argument("--discovered-surface-json")
    p_cov.add_argument("--format", choices=["text", "json"], default="text")
    p_cov.set_defaults(func=cmd_coverage)

    p_ta = sub.add_parser("test-adapter", help="run runner.yaml integration-test adapter (e.g. JUnit XML)")
    p_ta.add_argument("--root", default=".")
    p_ta.add_argument("--feature")
    p_ta.add_argument("--format", choices=["text", "json"], default="text")
    p_ta.set_defaults(func=cmd_test_adapter)

    p_frz = sub.add_parser("freeze", help="freeze a feature's behavior contract into tests/frozen/")
    p_frz.add_argument("--root", default=".")
    p_frz.add_argument("--feature")
    p_frz.add_argument("--out")
    p_frz.add_argument("--holdout-out")
    p_frz.add_argument("--require-holdout", action="store_true")
    p_frz.add_argument("--verify-discriminating", action="store_true")
    p_frz.set_defaults(func=cmd_freeze)

    p_rf = sub.add_parser("run-frozen", help="run a frozen suite against an implementation")
    p_rf.add_argument("suite")
    p_rf.add_argument("--source", required=True)
    p_rf.add_argument("--root", default=".")
    p_rf.add_argument("--interpreter-json")
    p_rf.add_argument("--runner-config-json")
    p_rf.set_defaults(func=cmd_run_frozen)

    p_acc = sub.add_parser("accept", help="audit old -> new frozen suite against accepted CHG")
    p_acc.add_argument("--root", default=".")
    p_acc.add_argument("--old", required=True)
    p_acc.add_argument("--new", required=True)
    p_acc.add_argument("--change", required=True)
    p_acc.set_defaults(func=cmd_accept)

    p_prot = sub.add_parser("protect", help="audit frozen suites and CHG authorization between Git refs")
    p_prot.add_argument("--root", default=".")
    p_prot.add_argument("--base", required=True)
    p_prot.add_argument("--head", default="HEAD")
    p_prot.add_argument("--allow-inline-chg", action="store_true")
    p_prot.add_argument("--format", choices=["json", "markdown"], default="json")
    p_prot.set_defaults(func=cmd_protect)

    p_gate = sub.add_parser("gate", help="unified fail-closed gate (protect + contract + check + reconcile + frozen)")
    p_gate.add_argument("--root", default=".")
    p_gate.add_argument("--base")
    p_gate.add_argument("--head", default=None)
    p_gate.add_argument("--allow-inline-chg", action="store_true")
    p_gate.add_argument("--feature", action="append", default=[])
    p_gate.add_argument("--holdout")
    p_gate.add_argument("--checkout-head", action="store_true", default=None)
    p_gate.add_argument("--no-checkout-head", action="store_false", dest="checkout_head")
    p_gate.add_argument("--format", choices=["json", "markdown"], default="json")
    p_gate.add_argument("--out")
    p_gate.set_defaults(func=cmd_gate)

    p_reg = sub.add_parser("regen", help="emit pack-only regeneration prompt")
    p_reg.add_argument("--root", default=".")
    p_reg.add_argument("--feature")
    p_reg.add_argument("--out")
    p_reg.set_defaults(func=cmd_regen)

    p_diff = sub.add_parser("diff", help="compare implementations pairwise on a frozen suite")
    p_diff.add_argument("--root", default=".")
    p_diff.add_argument("--feature")
    p_diff.add_argument("--suite")
    p_diff.add_argument("--impl", action="append", required=True, metavar="NAME=PATH")
    p_diff.add_argument("--out")
    p_diff.set_defaults(func=cmd_diff)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"bp: error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
