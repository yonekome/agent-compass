from dataclasses import asdict
from decimal import Decimal
import json
import unittest

from agent_compass.agent_mode import Decision, changes_between, manifest, record_review, validate_review
from agent_compass.providers.common import ProviderError
from agent_compass.vm_agent_mock import CHECKS, EDIT, JOB, request_fields, verified_packet
from experiments.vm_guest import parse_request


class VMAgentMockTests(unittest.TestCase):
    def test_fixed_operation_rejects_unapproved_or_altered_fields(self):
        fields = request_fields(JOB.approval_hash())
        request = dict(version=1, scope="synthetic", operation="agent-mock", **fields)
        self.assertEqual(parse_request(json.dumps(request).encode()), ("agent-mock", "", {}))
        for changed in (
            {"scope": "public-oss"}, {"approval": "wrong"}, {"files": []},
            {"command": "arbitrary"}, {"files": [{"name": "../main.py", "base64": "eA=="}]},
        ):
            with self.subTest(changed=changed), self.assertRaises(ProviderError):
                parse_request(json.dumps({**request, **changed}).encode())

    def test_host_recomputes_diff_and_binds_review(self):
        before = dict(JOB.files)
        approval = JOB.approval_hash()
        result = {
            "changes": [asdict(c) for c in changes_between(before, {**before, "main.py": EDIT}, JOB.editable)],
            "checks": list(CHECKS), "baseline_sha256": manifest(before), "job_sha256": approval,
            "elapsed_seconds": Decimal("0.02"),
        }
        packet = verified_packet(result, approval)
        validate_review(record_review(packet, Decision.APPROVE), packet, JOB)
        for changed in ({"changes": []}, {"checks": []}, {"baseline_sha256": "wrong"},
                        {"job_sha256": "wrong"}, {"elapsed_seconds": -1}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                verified_packet({**result, **changed}, approval)
