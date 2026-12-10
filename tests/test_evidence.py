import unittest

from experiments.evidence import cited_excerpts


class EvidenceTests(unittest.TestCase):
    def test_variable_width_ids_are_matched_in_packet_order(self):
        packet = "L345 HDR warning\nL850 old ABI\nL2151 init failure\nD4 six channels"
        report = "根拠L850とL345、L2151およびD4。B42とL999は別。XL345は別。"
        excerpt, missing = cited_excerpts(packet, report)
        self.assertEqual(excerpt, packet)
        self.assertEqual(missing, ("L999",))

    def test_ranges_only_resolve_actual_source_entries(self):
        packet = "L345 a\nL346 b\nL999 unrelated\nD1 c\nD3 d"
        excerpt, missing = cited_excerpts(packet, "L345–347、D1-D3、L345")
        self.assertEqual(excerpt, "L345 a\nL346 b\nD1 c\nD3 d")
        self.assertEqual(missing, ())

    def test_duplicate_source_ids_are_rejected(self):
        with self.assertRaises(ValueError):
            cited_excerpts("D1 first\nD1 second", "D1")
