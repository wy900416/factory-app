"""Boundary and behavior-pack YAML validation."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import yaml

from bpack.compare import ComparatorError, validate_comparator

_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

STATE_MODES = {"inside", "outside", "shared", "read-only"}
CLOCK_MODES = {"fixed", "injectable", "real"}


def safe_load_yaml(text: str):
    """Parse YAML using libyaml's CSafeLoader when available."""
    return yaml.load(text, Loader=_YAML_LOADER)


class ValidationError(ValueError):
    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


def load_yaml(path: str | Path) -> dict:
    try:
        data = safe_load_yaml(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValidationError([f"{path}: {exc}"]) from exc
    except yaml.YAMLError as exc:
        raise ValidationError([f"{path}: invalid YAML ({exc})"]) from exc
    if not isinstance(data, dict):
        raise ValidationError([f"{path}: document must be a mapping"])
    return data


def boundary_id(boundary: dict) -> str:
    return f"{boundary.get('system')}@{boundary.get('version')}"


def _require(mapping: dict, keys: tuple[str, ...], prefix: str) -> list[str]:
    return [f"{prefix}: missing `{key}`" for key in keys if key not in mapping]


def validate_boundary(boundary: dict) -> list[str]:
    errors = _require(
        boundary,
        ("system", "owner", "version", "declared_at", "faces", "outcomes",
         "state", "env", "comparators", "unknowns"),
        "boundary",
    )
    if "system" in boundary and (not isinstance(boundary["system"], str) or not boundary["system"]):
        errors.append("boundary: system must be a non-empty string")
    if "owner" in boundary and (not isinstance(boundary["owner"], str) or not boundary["owner"]):
        errors.append("boundary: owner must be a non-empty string")
    if "version" in boundary and boundary["version"] in ("", None):
        errors.append("boundary: version must not be empty")
    if "declared_at" in boundary and (not isinstance(boundary["declared_at"], (str, date)) or not boundary["declared_at"]):
        errors.append("boundary: declared_at must be a date or a non-empty string")

    if "faces" in boundary:
        faces = boundary["faces"]
        if not isinstance(faces, dict):
            errors.append("boundary.faces must be a mapping")
        else:
            for key in ("upstream", "user", "downstream"):
                if key not in faces:
                    errors.append(f"boundary.faces: missing `{key}`")
            upstream = faces.get("upstream")
            if not isinstance(upstream, list) or not upstream:
                errors.append("boundary.faces.upstream must be a non-empty list")
            else:
                for index, face in enumerate(upstream):
                    where = f"boundary.faces.upstream[{index}]"
                    if not isinstance(face, dict):
                        errors.append(f"{where} must be a mapping")
                        continue
                    if not face.get("protocol"):
                        errors.append(f"{where}: missing `protocol`")
                    ops = face.get("operations")
                    if not isinstance(ops, list) or not ops or not all(isinstance(o, str) and o for o in ops):
                        errors.append(f"{where}: operations must be a non-empty list of strings")
            user = faces.get("user")
            if not isinstance(user, list) or not user:
                errors.append("boundary.faces.user must be a non-empty list")
            else:
                for index, face in enumerate(user):
                    where = f"boundary.faces.user[{index}]"
                    if not isinstance(face, dict):
                        errors.append(f"{where} must be a mapping")
                        continue
                    if not face.get("surface"):
                        errors.append(f"{where}: missing `surface`")
                    obs = face.get("observables")
                    if not isinstance(obs, list) or not obs or not all(isinstance(o, str) and o for o in obs):
                        errors.append(f"{where}: observables must be a non-empty list of strings")
            downstream = faces.get("downstream")
            if not isinstance(downstream, list):
                errors.append("boundary.faces.downstream must be a list (empty is allowed)")
            else:
                seen_names: set[str] = set()
                seen_envs: set[str] = set()
                for index, face in enumerate(downstream):
                    where = f"boundary.faces.downstream[{index}]"
                    if not isinstance(face, dict):
                        errors.append(f"{where} must be a mapping")
                        continue
                    name = face.get("name")
                    if not isinstance(name, str) or not name.strip():
                        errors.append(f"{where}: missing non-empty `name`")
                    elif name in seen_names:
                        errors.append(f"{where}: duplicate downstream name {name!r}")
                    else:
                        seen_names.add(name)
                    kind = face.get("kind")
                    if not isinstance(kind, str) or not kind.strip():
                        errors.append(f"{where}: missing non-empty `kind`")
                        continue
                    if kind == "http":
                        base_url_env = face.get("base_url_env")
                        if not isinstance(base_url_env, str) or not base_url_env.strip():
                            errors.append(f"{where}: http downstream needs non-empty `base_url_env`")
                        elif base_url_env in seen_envs:
                            errors.append(f"{where}: duplicate `base_url_env` {base_url_env!r}")
                        else:
                            seen_envs.add(base_url_env)
                        if "record_headers" in face:
                            rec_headers = face["record_headers"]
                            if not isinstance(rec_headers, list) or not all(
                                isinstance(h, str) and h.strip() for h in rec_headers
                            ):
                                errors.append(
                                    f"{where}: `record_headers` must be a list of non-empty strings"
                                )
                    elif kind == "kafka":
                        bootstrap_env = face.get("bootstrap_env")
                        if not isinstance(bootstrap_env, str) or not bootstrap_env.strip():
                            errors.append(f"{where}: kafka downstream needs non-empty `bootstrap_env`")
                        elif bootstrap_env in seen_envs:
                            errors.append(f"{where}: duplicate `bootstrap_env` {bootstrap_env!r}")
                        else:
                            seen_envs.add(bootstrap_env)
                        if "topics" in face:
                            topics = face["topics"]
                            if not isinstance(topics, list) or not all(
                                isinstance(t, str) and t.strip() for t in topics
                            ):
                                errors.append(
                                    f"{where}: `topics` must be a list of non-empty strings"
                                )
                    elif kind == "tcp":
                        addr_env = face.get("addr_env")
                        port_env = face.get("port_env")
                        host_env = face.get("host_env")
                        has_addr = isinstance(addr_env, str) and bool(addr_env.strip())
                        has_port = isinstance(port_env, str) and bool(port_env.strip())
                        if not (has_addr or has_port):
                            errors.append(f"{where}: tcp downstream needs non-empty `addr_env` or `port_env`")
                        for env_name in (addr_env, port_env, host_env):
                            if isinstance(env_name, str) and env_name.strip():
                                if env_name in seen_envs:
                                    errors.append(f"{where}: duplicate tcp env {env_name!r}")
                                else:
                                    seen_envs.add(env_name)

    if "outcomes" in boundary:
        outcomes = boundary["outcomes"]
        if not isinstance(outcomes, dict) or not outcomes:
            errors.append("boundary.outcomes must be a non-empty mapping")
        elif not all(isinstance(k, str) and k and isinstance(v, str) and v for k, v in outcomes.items()):
            errors.append("boundary.outcomes keys and values must be non-empty strings")

    exclude = boundary.get("exclude", [])
    if not isinstance(exclude, list):
        errors.append("boundary.exclude must be a list")
    else:
        for index, item in enumerate(exclude):
            where = f"boundary.exclude[{index}]"
            if not isinstance(item, dict):
                errors.append(f"{where} must be a mapping")
                continue
            for field in ("what", "why", "risk_owner"):
                if not item.get(field):
                    errors.append(f"{where}: missing `{field}`")

    if "state" in boundary:
        state = boundary["state"]
        if not isinstance(state, dict):
            errors.append("boundary.state must be a mapping")
        else:
            for name, decl in state.items():
                where = f"boundary.state[{name!r}]"
                if not isinstance(decl, dict):
                    errors.append(f"{where} must be a mapping")
                    continue
                mode = decl.get("mode")
                if mode not in STATE_MODES:
                    errors.append(f"{where}: mode must be one of {sorted(STATE_MODES)}, got {mode!r}")
                    continue
                if mode == "inside":
                    has_legacy = bool(decl.get("snapshot") and decl.get("reset"))
                    has_modern = bool(decl.get("kind") and decl.get("target"))
                    if not (has_legacy or has_modern):
                        errors.append(
                            f"{where}: inside needs `snapshot` and `reset` (or `kind` and `target`)"
                        )
                    if "kind" in decl or "target" in decl:
                        kind = decl.get("kind")
                        if kind not in {"fs", "sqlite"}:
                            errors.append(
                                f"{where}: inside `kind` must be 'fs' or 'sqlite', got {kind!r}"
                            )
                        target = decl.get("target")
                        if not isinstance(target, str) or not target.strip():
                            errors.append(
                                f"{where}: inside `target` must be a non-empty relative path"
                            )
                        else:
                            target_path = Path(target)
                            if (
                                target_path.is_absolute()
                                or ".." in target_path.parts
                                or target_path.as_posix() in (".", "")
                            ):
                                errors.append(
                                    f"{where}: inside `target` must be a relative path inside the workspace: {target!r}"
                                )
                if mode == "outside" and not (decl.get("replay") and decl.get("contract")):
                    errors.append(f"{where}: outside needs `replay` and `contract`")
                if mode == "shared" and not decl.get("contract"):
                    errors.append(f"{where}: shared needs `contract`")
                if mode == "read-only" and not decl.get("paths"):
                    errors.append(f"{where}: read-only needs `paths`")

    if "env" in boundary:
        env = boundary["env"]
        if not isinstance(env, dict):
            errors.append("boundary.env must be a mapping")
        elif "clock" not in env:
            errors.append("boundary.env: missing `clock`")
        else:
            clock = env["clock"]
            if isinstance(clock, str):
                if clock not in CLOCK_MODES:
                    errors.append(f"boundary.env.clock: unknown mode {clock!r}")
            elif isinstance(clock, dict):
                if clock.get("mode") not in CLOCK_MODES:
                    errors.append(f"boundary.env.clock.mode must be one of {sorted(CLOCK_MODES)}")
            else:
                errors.append("boundary.env.clock must be a mode string or a mapping")

    if "comparators" in boundary:
        comparators = boundary["comparators"]
        if not isinstance(comparators, list) or not comparators:
            errors.append("boundary.comparators must be a non-empty list")
        else:
            for spec in comparators:
                try:
                    validate_comparator(spec)
                except ComparatorError as exc:
                    errors.append(f"boundary.comparators: {exc}")

    if boundary.get("unknowns"):
        errors.append("boundary.unknowns is non-empty; no equivalence claim is allowed")
    return errors


def _validate_inline_known_deviations(value: object) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        return ["pack.known_deviations must be a list"]
    errors: list[str] = []
    for index, item in enumerate(value):
        where = f"pack.known_deviations[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{where} must be a mapping")
            continue
        if not item.get("id"):
            errors.append(f"{where}: missing `id`")
        if not item.get("reason") and not item.get("symptom"):
            errors.append(f"{where}: needs `reason` or `symptom`")
    return errors


def validate_pack(pack: dict, boundary: dict | None = None) -> list[str]:
    errors = _require(pack, ("pack", "version", "boundary", "owner", "updated_at", "behaviors"), "pack")
    if "pack" in pack and (not isinstance(pack["pack"], str) or not pack["pack"]):
        errors.append("pack: pack must be a non-empty string")
    if "owner" in pack and (not isinstance(pack["owner"], str) or not pack["owner"]):
        errors.append("pack: owner must be a non-empty string")
    if "boundary" in pack and boundary is not None and pack["boundary"] != boundary_id(boundary):
        errors.append(
            f"pack.boundary {pack['boundary']!r} does not match {boundary_id(boundary)!r}"
        )
    if "known_deviations" in pack:
        errors.extend(_validate_inline_known_deviations(pack.get("known_deviations")))

    declared_paths: set[str] = set()
    if boundary is not None and isinstance(boundary.get("comparators"), list):
        declared_paths = {c.get("path") for c in boundary["comparators"] if isinstance(c, dict)}

    if "behaviors" not in pack:
        return errors
    behaviors = pack["behaviors"]
    if not isinstance(behaviors, list) or not behaviors:
        errors.append("pack.behaviors must be a non-empty list")
        return errors
    seen: set[str] = set()
    for index, behavior in enumerate(behaviors):
        where = f"pack.behaviors[{index}]"
        if not isinstance(behavior, dict):
            errors.append(f"{where} must be a mapping")
            continue
        bid = behavior.get("id")
        if not bid:
            errors.append(f"{where}: missing `id`")
        elif bid in seen:
            errors.append(f"{where}: duplicate behavior id {bid!r}")
        else:
            seen.add(bid)

        if not behavior.get("title"):
            errors.append(f"{where}: missing `title`")

        # Reject legacy v1 fields with explicit migration guidance.
        if "verifier" in behavior:
            errors.append(
                f"{where}: legacy `verifier: {behavior['verifier']!r}` is removed in v2; "
                "migrate to `evidence: {kind: test, tests: [...]}` or `evidence: {kind: trace, examples: [...]}`"
            )
            continue
        if "test" in behavior:
            errors.append(
                f"{where}: legacy single-value `test:` is not supported in v2; "
                "migrate to `evidence: {kind: test, tests: [...]}`"
            )
            continue

        evidence = behavior.get("evidence")
        has_v2_evidence = isinstance(evidence, dict)
        if not has_v2_evidence:
            # Allow trace behaviors written in the classic v1 format (without verifier/test)
            # so existing trace-only contracts keep validating during migration.
            if "examples" in behavior and behavior.get("given") and behavior.get("when") and behavior.get("then"):
                evidence = {"kind": "trace", "examples": behavior.get("examples")}
            else:
                errors.append(
                    f"{where}: missing `evidence` mapping "
                    "(`evidence: {kind: test, tests: [...]}` or `evidence: {kind: trace, examples: [...]}`)"
                )
                continue

        if isinstance(evidence, dict) and "test" in evidence:
            errors.append(
                f"{where}: legacy single-value `evidence.test` is not supported in v2; "
                "use a non-empty list `evidence.tests: [...]`"
            )
            continue

        kind = str(evidence.get("kind") or "").strip().lower()
        if kind not in {"test", "trace"}:
            errors.append(f"{where}: `evidence.kind` must be 'test' or 'trace', got {evidence.get('kind')!r}")
            continue

        if "outcomes" in behavior and behavior["outcomes"] is not None:
            out_val = behavior["outcomes"]
            declared_outcomes = set((boundary or {}).get("outcomes") or {})
            if not isinstance(out_val, list) or not all(isinstance(o, str) and o.strip() for o in out_val):
                errors.append(f"{where}: `outcomes` must be a list of non-empty strings")
            elif declared_outcomes:
                for o in out_val:
                    if o not in declared_outcomes:
                        errors.append(f"{where}: outcome {o!r} is not declared in boundary.outcomes")

        if "requirements" in behavior and behavior["requirements"] is not None:
            reqs = behavior["requirements"]
            if not isinstance(reqs, list) or not all(isinstance(r, str) and r.strip() for r in reqs):
                errors.append(f"{where}: `requirements` must be a list of non-empty strings")

        if kind == "test":
            tests = evidence.get("tests")
            if not isinstance(tests, list) or not tests or not all(isinstance(t, str) and t.strip() for t in tests):
                errors.append(f"{where}: `evidence.kind: test` requires a non-empty `evidence.tests` list")
            tag = evidence.get("tag")
            if tag is not None and (not isinstance(tag, str) or not tag.strip()):
                errors.append(f"{where}: `evidence.tag` must be a non-empty string when provided")
            comparators = behavior.get("comparators")
            if comparators is not None:
                if not isinstance(comparators, list):
                    errors.append(f"{where}: comparators must be a list")
                elif declared_paths:
                    for path in comparators:
                        if path not in declared_paths:
                            errors.append(f"{where}: comparator {path!r} is not declared in the boundary")
        else:
            examples = evidence.get("examples")
            if not isinstance(examples, list) or not examples or not all(isinstance(e, str) and e for e in examples):
                errors.append(f"{where}: `evidence.kind: trace` requires a non-empty `evidence.examples` list")
            comparators = behavior.get("comparators")
            if not isinstance(comparators, list) or not comparators:
                errors.append(f"{where}: comparators must be a non-empty list")
            elif declared_paths:
                for path in comparators:
                    if path not in declared_paths:
                        errors.append(f"{where}: comparator {path!r} is not declared in the boundary")

        if not has_v2_evidence:
            for field in ("given", "when", "then"):
                if not behavior.get(field):
                    errors.append(f"{where}: missing `{field}`")
            if "since" not in behavior:
                errors.append(f"{where}: missing `since`")
        if "invariants" in behavior and not isinstance(behavior["invariants"], list):
            errors.append(f"{where}: invariants must be a list")
    return errors


def validate(boundary: dict, pack: dict | None = None) -> list[str]:
    errors = validate_boundary(boundary)
    if pack is not None:
        errors += validate_pack(pack, boundary)
    return errors
