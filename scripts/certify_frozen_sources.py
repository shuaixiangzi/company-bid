"""Issue a local reuse reference after verifying a preserved N1/N2 run offline."""
import argparse
import json
from pathlib import Path
import platform

from audit_frozen_planning import ReplayContext, controlled_existing, no_external_access, sha256
from audit_n2_source_items import authenticate
from company_bid.frozen_source_reuse import CONFIG_KEY, issue_reuse_certificate
from company_bid.planning import verify_extraction_inputs
from company_bid.storage import LocalStore


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--run", required=True)
    parser.add_argument("--frozen-plan", type=Path, required=True)
    args = parser.parse_args()
    controlled = (Path(__file__).resolve().parents[1] / ".local").resolve(strict=True)
    runtime = controlled_existing(args.runtime, controlled)
    request_plan = json.loads(controlled_existing(args.frozen_plan, controlled).read_bytes())
    store = LocalStore(runtime)
    state_path = store.run_dir(args.run) / "state.json"
    state_sha = sha256(state_path.read_bytes())
    state = store.read_state(args.run)
    context = ReplayContext({"run_purpose": "legacy_diagnostic_replay"})
    platform.system()
    with no_external_access(context):
        frozen, extracted, source_evidence = authenticate(store, request_plan, state)
        verified = verify_extraction_inputs(extracted, frozen["parsed"], frozen["manifest"], legacy_sources=True)
    reference = issue_reuse_certificate(store, args.run, state_sha, verified, source_evidence)
    print(json.dumps({CONFIG_KEY: reference, "window_count": len(source_evidence), "external_calls": len(context.denied)}))


if __name__ == "__main__":
    main()
