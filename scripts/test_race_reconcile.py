import unittest

from race_reconcile import reconcile_claim


class Admission:
    def __init__(self):
        self.releases = []
    def release(self, *args, **kwargs):
        self.releases.append((args, kwargs))
        return True


class Provider:
    def __init__(self, states, cancel=True, not_dispatched=False):
        self.states = list(states)
        self.canceled = []
        self.cancel_result = cancel
        self.not_dispatched = not_dispatched
    def observe(self, worker):
        return self.states.pop(0)
    def cancel_if_unassigned(self, worker):
        self.canceled.append(worker)
        return self.cancel_result
    def definitely_not_dispatched(self, claim):
        return self.not_dispatched


def state(**fields):
    result = {'worker': 'run-1', 'status': 'queued', 'runner_id': None, 'runner_name': None, 'terminal': False}
    result.update(fields)
    return result


class ReconcileTests(unittest.TestCase):
    def run_claim(self, provider, worker='run-1'):
        admission = Admission()
        result = reconcile_claim(admission, provider, 'claim', worker, operation_id='reconcile-1')
        return result, admission.releases

    def test_queued_but_assigned_is_not_canceled(self):
        provider = Provider([state(runner_id=123, runner_name='runner')])
        result, releases = self.run_claim(provider)
        self.assertEqual(result, 'held_assigned_or_active')
        self.assertEqual((provider.canceled, releases), ([], []))

    def test_assignment_between_reads_prevents_cancellation(self):
        provider = Provider([state(), state(runner_id=123)])
        result, releases = self.run_claim(provider)
        self.assertEqual(result, 'held_changed')
        self.assertEqual((provider.canceled, releases), ([], []))

    def test_unassigned_cancel_requires_terminal_confirmation(self):
        provider = Provider([state(), state(), state()])
        result, releases = self.run_claim(provider)
        self.assertEqual(result, 'held_until_terminal')
        self.assertEqual((provider.canceled, releases), (['run-1'], []))

    def test_terminal_worker_releases(self):
        provider = Provider([state(), state(), state(status='completed', terminal=True)])
        result, releases = self.run_claim(provider)
        self.assertEqual(result, 'released')
        self.assertEqual(len(releases), 1)

    def test_ambiguous_dispatch_stays_held(self):
        result, releases = self.run_claim(Provider([]), worker=None)
        self.assertEqual((result, releases), ('held_ambiguous_dispatch', []))

    def test_verified_never_dispatched_can_release(self):
        result, releases = self.run_claim(Provider([], not_dispatched=True), worker=None)
        self.assertEqual(result, 'released')
        self.assertEqual(len(releases), 1)


if __name__ == '__main__':
    unittest.main()
