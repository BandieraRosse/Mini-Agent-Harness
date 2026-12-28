import json
import unittest


DEEPSEEK_CHAT_URL = "https://api.deepseek.com/chat/completions"


class APICase(unittest.TestCase):
    @staticmethod
    def stream_chunk(delta, finish=None, **choice_fields):
        return ('data: ' + json.dumps({'choices': [{
            'index': 0, 'delta': delta, 'finish_reason': finish, **choice_fields,
        }]}) + '\n\n').encode()
