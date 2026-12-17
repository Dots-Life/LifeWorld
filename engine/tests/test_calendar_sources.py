from copy import deepcopy
from datetime import datetime
from lifeworld.core.world import World
from lifeworld.domain.calendar import CalendarSystem
from lifeworld.domain.organizations import OrganizationSystem
from lifeworld.kernel import CommandEnvelope


def call(w,op,actor,**payload):
    from lifeworld.authoring.contracts import capability
    capability(op).validate_input(payload)
    return w.kernel.execute_batch((CommandEnvelope(op,payload,actor_ref=actor,source='system:test'),))


def build():
    w=World(epoch=datetime.fromisoformat('2026-09-29T09:00:00+08:00'))
    w.register_system(OrganizationSystem(w.ctx));w.register_system(CalendarSystem(w.ctx))
    for key in ['employer','hotel']:w.get_system('organizations').add('organization:'+key,key,'service')
    return w


def publish(w,**changes):
    p=dict(source_id='leave:1',owner_id='person',title='已批准休假',start_at='2026-10-01T00:00:00+08:00',end_at='2026-10-04T00:00:00+08:00',timezone='Asia/Shanghai',all_day=True,location='',notes='年假3日',status='confirmed',expected_revision=0)
    p.update(changes);return call(w,'calendar.source.publish','organization:employer',**p)


def subscribe(w,**changes):
    p=dict(source_id='leave:1',expected_revision=1,expected_subscription_revision=0,subscribe=True)
    p.update(changes);return call(w,'calendar.source.subscribe','person',**p)


def test_provider_updates_only_explicit_subscriptions_and_keeps_personal_reminder():
    w=build();assert publish(w).ok;c=w.get_system('calendar')
    assert c.get_calendar('person')==[]
    assert subscribe(w).ok;e=c.get_calendar('person')[0]
    assert call(w,'calendar.event.reminder','person',event_id=e['event_id'],expected_revision=e['revision'],reminder_minutes=60).ok
    assert publish(w,expected_revision=1,start_at='2026-10-02T00:00:00+08:00',end_at='2026-10-05T00:00:00+08:00').ok
    updated=c.get_calendar('person')[0]
    assert updated['event_id']==e['event_id'] and updated['reminder_minutes']==60
    assert len(c.get_calendar('person'))==1
    assert publish(w,expected_revision=2,status='cancelled').ok
    assert c.get_calendar('person')[0]['status']=='cancelled'


def test_source_ownership_read_privacy_and_stale_subscription_reject_without_mutation():
    w=build();assert publish(w).ok
    source=w.get_system('calendar').sources['leave:1']
    p={k:v for k,v in source.items() if k not in {'provider_id','revision','subscription_revision','subscribed','updated_at'}}
    assert not call(w,'calendar.source.publish','organization:hotel',**p,expected_revision=1).ok
    assert not call(w,'calendar.source.publish','person',**p,expected_revision=1).ok
    assert not call(w,'calendar.source.subscribe','stranger',source_id='leave:1',expected_revision=1,expected_subscription_revision=0,subscribe=True).ok
    before=deepcopy(w.get_system('calendar').snapshot())
    value=w.kernel.registry.query('calendar.source.read',{'source_id':'leave:1'},actor_ref='stranger',resource_ref='calendar-source:leave:1',constraints={})
    assert value['source'] is None
    assert before==w.get_system('calendar').snapshot()
    assert publish(w,expected_revision=1,notes='休假交接已完成').ok
    assert not subscribe(w).ok
    assert w.get_system('calendar').get_calendar('person')==[]


def test_unsubscribe_does_not_cancel_business_and_snapshot_preserves_link():
    w=build();assert publish(w).ok;assert subscribe(w).ok;c=w.get_system('calendar')
    e=c.get_calendar('person')[0]
    assert not call(w,'calendar.event.update','person',event_id=e['event_id'],title='伪造时间').ok
    assert not call(w,'calendar.event.cancel','person',event_id=e['event_id']).ok
    assert subscribe(w,subscribe=False,expected_subscription_revision=1).ok
    assert c.sources['leave:1']['status']=='confirmed' and c.get_calendar('person')[0]['status']=='cancelled'
    assert publish(w,expected_revision=1,title='休假（已完成交接）').ok
    assert c.get_calendar('person')[0]['status']=='cancelled'
    snapshot=deepcopy(c.snapshot());c.restore(snapshot);assert c.snapshot()==snapshot
    assert subscribe(w,expected_revision=2,expected_subscription_revision=2).ok
    assert len(c.get_calendar('person'))==1
