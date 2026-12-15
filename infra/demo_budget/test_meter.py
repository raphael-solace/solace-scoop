"""Use synthetic dollar amounts only. No provider, customer or production calls."""
from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch
import meter

T = datetime(2026,12,16,10,tzinfo=timezone.utc)
M = meter.MICRO


def start(amount=0):
    state={'cap':100*M,'fx':'1.0733','fx_day':'2026-12-15'}
    meter.observe(state,T,('key-1/window-1',meter.micro(amount),200*M))
    return state


def hold(state,scheduled=False):
    return meter.transact(state,dict(op='reserve',kind='search',automatic=scheduled),T)


class BudgetTests(TestCase):
    def test_limit_is_shared_and_scheduled_stops_first(self):
        state=start(65)
        self.assertFalse(hold(state, True)['ok'])
        self.assertTrue(hold(state)['ok'])
        state=start(99.93)
        self.assertFalse(hold(state)['ok'])
        self.assertFalse(state['pending'])

    def test_concurrent_holds_and_receipts(self):
        s=start(99.9)
        ticket=hold(s)['ticket']
        self.assertFalse(hold(s)['ok'])
        event={'op':'finish','ticket':ticket,'cost':'0.019'}
        meter.transact(s,event,T)
        meter.transact(s,event,T)
        self.assertEqual(s['local'],99919000)
        self.assertTrue(hold(s)['ok'])

    def test_expired_ticket_costs_full_reservation(self):
        state=start(99.92)
        hold(state)
        result=meter.transact(state,{'op':'status'},T+timedelta(seconds=305))
        self.assertEqual(result['remaining'],0)
        self.assertEqual(result['pending'],0)

    def test_ledger_keeps_spend_across_key_changes_and_provider_resets(self):
        state=start(32)
        meter.observe(state,T,('key-1/window-1',23*M,200*M))
        meter.observe(state,T,('key-2/window-1',22*M,200*M))
        meter.observe(state,T,('key-2/window-2',46*M,200*M))
        self.assertEqual(state['observed'],100*M)
        self.assertFalse(hold(state)['ok'])

    def test_midnight_counter_carries_preceding_provider_sample(self):
        state=start(92)
        month=T.replace(year=2027,month=1,day=1)
        meter.observe(state,month,('key-1/window-1',93*M,200*M))
        self.assertEqual(state['observed'],M)
        self.assertTrue(hold(state)['ok'])

    def test_smaller_provider_limit(self):
        state=start(0)
        meter.observe(state,T,('key-1/window-1',10*M,10*M))
        self.assertFalse(hold(state)['ok'])

    def test_ecb_conversion_and_outage(self):
        state=start()
        with patch.object(meter,'get',return_value=b'<Envelope><Cube time="2026-12-15"><Cube currency="USD" rate="0.90"/></Cube></Envelope>'):
            meter.refresh_rate(state,T)
        self.assertEqual(state['cap'],85500000)
        with patch.object(meter,'get',side_effect=TimeoutError()):
            meter.refresh_rate(state,T+timedelta(days=1))
            self.assertRaises(ValueError,meter.refresh_rate,state,T+timedelta(days=8))

    def test_no_client_can_choose_the_amount_of_a_hold(self):
        state=start(99.95)
        event=dict(op='reserve',kind='search',amount=0)
        self.assertFalse(meter.transact(state,event,T)['ok'])
        self.assertFalse(meter.transact(state,{**event,'kind':'unknown'},T)['ok'])
