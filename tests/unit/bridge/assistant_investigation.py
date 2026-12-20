"""Script editorial decisions separately from the review replies. Keep both in the request log."""

import json

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.test_bridge_handlers_assistant import _text_reply


class EditorialTransport(QueuedTransport):
    def __init__(self, replies, action="ask_user"):
        super().__init__(replies)
        self.action = action
        self.plans = []

    async def execute(self, url, headers, payload, timeout):
        text = payload["messages"][-1]["content"]
        if text.startswith('{"instructions":') and '"cases":' in text:
            self.plans.append(payload)
            answers = []
            for item in json.loads(text)["cases"]:
                form = max(item["distribution"], key=item["distribution"].get)
                record = {
                    "key": item["key"],
                    "action": self.action,
                    "groups": list(item["groups"]),
                    "question": f"「{item['term']}」采用哪个译名？",
                    "impact": "影响后续人物识别。",
                    "reason": "同一人物出现多种写法。",
                    "recommendation": form.split()[-1],
                    "evidence_ids": [v[0][0] for v in item["examples"].values()],
                }
                answers.append(json.dumps(record))
            return _text_reply("\n".join(answers))
        return await super().execute(url, headers, payload, timeout)
