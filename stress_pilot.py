"""Explicit live mode for stress_evaluation. Use only with authorized fixture data."""
import json
import time
import urllib.request
from ai_mapping import unique_json_object
from server_config import ai_config, completion_url


def call_pilot(payload, timeout, audit):
    provider, key, model = ai_config()
    audit.update(provider=provider, model=model, request=payload)
    started = time.monotonic()
    try:
        if not key:
            raise ValueError('Missing configured provider credential')
        req = urllib.request.Request(completion_url(provider), data=json.dumps(payload).encode(),
            headers={'Content-Type':'application/json','Authorization':'Bearer '+key})
        with urllib.request.urlopen(req, timeout=min(timeout, 20)) as response:
            body=json.load(response)
        audit['response']=body
        audit['usage']=body.get('usage')
        choice=body['choices'][0]
        if choice.get('finish_reason')!='stop' or choice['message'].get('refusal'):
            raise ValueError('Incomplete response or refusal')
        return json.loads(choice['message']['content'],object_pairs_hook=unique_json_object)
    except Exception as error:
        audit['error']=str(error)
        raise
    finally:
        audit['latency_seconds']=time.monotonic()-started
