import unittest

import test_mirror_wait as mirror
from test_work_extension import at


class WorkerOffMessageTest(unittest.TestCase):
    setUp = mirror.MirrorWaitTest.setUp
    post = mirror.MirrorWaitTest.post
    lists = mirror.MirrorWaitTest.lists

    def test_signoff_after_reason_hides_wait_and_free_until_shift_changes(self):
        self.post('263', 1, mirror.OFFER, at(19, 32))
        self.assertIn('263', self.lists(at(21, 50))[1])
        signoff = 'Brother just now I have other plans I off ka🙏🏻🙏🏻'
        self.post('263', 2, signoff, at(21, 51, 58), sender=mirror.WORKER)
        self.post('263', 2, signoff, at(21, 51, 58), sender=mirror.WORKER)
        for instant in (at(23, 27), at(24, 35)):
            free, waiting = self.lists(instant)
            self.assertNotIn('263', free | waiting)
            self.assertIn('283', free)
        self.assertIn('263', self.lists(at(35, 1))[0])

    def test_questions_negations_future_and_reported_speech_leave_worker_on_duty(self):
        for mid, text in enumerate((
                'OFF now many days?', 'Boss, can I off ka', 'I off tomorrow', 'I am not off ka',
                'I have a question if I off ka', 'Brother I have plans tomorrow so I off ka',
                'She said I off ka', 'I am asking whether I off ka', 'I off ka?🙏🏻'), 1):
            self.post('263', mid, text, at(19), sender=mirror.WORKER)
        self.post('263', 20, 'I off ka', at(19), sender={'id': 3, 'is_bot': True})
        self.post('263', 21, 'I off ka', at(19), sender=mirror.WORKER,
                  forward_origin={'type': 'user', 'sender_user': mirror.WORKER})
        self.assertIn('263', self.lists(at(20))[0])
        self.post('263', 22, 'Sorry boss, I am off for today ka 🙏', at(20), sender=mirror.WORKER)
        self.assertNotIn('263', self.lists(at(20, 1))[0])


if __name__ == '__main__':
    unittest.main()
