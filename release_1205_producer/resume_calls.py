"""Continue an interrupted edition from actual provider responses for identical inputs."""
import hashlib
import json
from pathlib import Path


class ResumableModels:
    def __init__(self, model, file, provider):
        self.model = model
        self.file = file
        self.provider = provider
        self.records = provider.read(file, {})
        self.used = model.used

    def ask(self, stage, prompt, images=()):
        image_hashes = [hashlib.sha256(Path(image).read_bytes()).hexdigest() for image in images]
        request = json.dumps([stage, prompt, image_hashes], ensure_ascii=False, separators=(',', ':'))
        key = hashlib.sha256(request.encode()).hexdigest()
        if key in self.records:
            record = self.records[key]
            self.used.append({**record['provider'], 'replayed_exact_input': key})
            return record['answer']
        answer = self.model.ask(stage, prompt, images)
        self.records[key] = {'provider': dict(self.used[-1]), 'answer': answer}
        self.provider.save(self.file, self.records)
        return answer
