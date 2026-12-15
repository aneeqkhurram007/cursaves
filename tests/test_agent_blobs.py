import base64
import unittest

from cursor_saves.export import _extract_agent_blobs


def _field(num, value):
    return bytes([(num << 3) | 2, len(value)]) + value


class _FakeDB:
    def __init__(self, blobs):
        self.blobs = blobs

    def get_item_binary(self, key, table):
        return self.blobs.get(key.rsplit(":", 1)[1])


class NestedAgentBlobTests(unittest.TestCase):
    def test_follows_nested_references(self):
        turn, step, leaf = b"\x01" * 32, b"\x02" * 32, b"\x03" * 32
        store = {
            turn.hex(): _field(1, _field(2, step)),  # inside a submessage
            step.hex(): _field(1, leaf),
            leaf.hex(): b'{"role":"assistant"}',
        }
        state = "~" + base64.b64encode(_field(8, turn)).decode()
        blobs = _extract_agent_blobs({"conversationState": state}, _FakeDB(store))
        self.assertEqual(set(blobs), set(store))


if __name__ == "__main__":
    unittest.main()
