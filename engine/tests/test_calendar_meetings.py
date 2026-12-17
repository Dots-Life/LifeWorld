"""Meetings share canonical calendar records, permissions and replayable events."""
from copy import deepcopy
from datetime import datetime
from lifeworld.core.world import World
from lifeworld.domain.calendar import CalendarSystem
from lifeworld.kernel import CommandEnvelope
from lifeworld.authoring.contracts import capability


def world():
    w=World(seed=33,epoch=datetime.fromisoformat('2026-09-29T09:00:00+08:00'))
    w.register_system(CalendarSystem(w.ctx));return w


def command(w,op,p,actor='organizer'):
    capability(op).validate_input(p)
    return w.kernel.execute_batch((CommandEnvelope(op,p,actor_ref=actor,source='system:test'),))


def create(w,**changes):
    p=dict(meeting_id='weekly',expected_revision=0,title='项目周会',location='清禾科技',notes='讨论本周计划',
        timezone='Asia/Shanghai',all_day=False,start_local='2026-10-02T10:00:00',end_local='2026-10-02T11:00:00',
        repeat=dict(frequency='weekly',interval=1,count=3),attendees=[dict(person_id='attendee',required=True)])
    p.update(changes);r=command(w,'calendar.meeting.save',p);assert r.ok,(r.error_code,r.result);return r.result


def test_invitation_is_not_acceptance_and_attendee_cannot_move_organizer_meeting():
    w=world();m=create(w);calendar=w.get_system('calendar')
    assert all(e['status']=='tentative' for e in calendar.get_calendar('attendee'))
    r=command(w,'calendar.event.update',dict(event_id='weekly:1',title='偷偷修改'),'attendee')
    assert not r.ok and r.error_code=='calendar_meeting_owned'
    r=command(w,'calendar.meeting.respond',dict(meeting_id=m['meeting_id'],expected_revision=1,invitation_version=1,
        occurrence_id='',response='accepted',comment='可以参加',proposed_start='',proposed_end=''),'attendee')
    assert r.ok,r.result
    assert all(e['status']=='confirmed' for e in calendar.get_calendar('attendee'))
    assert calendar.meetings['weekly']['attendees'][1]['status']=='accepted'


def test_per_occurrence_attendance_is_scoped_and_tracks_current_replies():
    w=world();m=create(w);c=w.get_system('calendar')
    def read(person):return c._query_attendance({},person,'calendar:user:'+person,{})['attendance']
    assert read('outsider')==[]
    assert len(read('organizer'))==6 and len({r['attendance_id'] for r in read('organizer')})==6
    r=command(w,'calendar.meeting.respond',dict(meeting_id='weekly',expected_revision=m['revision'],invitation_version=1,occurrence_id='',response='accepted',comment='',proposed_start='',proposed_end=''),'attendee')
    changed=command(w,'calendar.meeting.change',dict(meeting_id='weekly',expected_revision=r.result['revision'],occurrence_id='1',scope='this',cancel=False,start_local='2026-10-02T11:00:00',end_local='2026-10-02T12:00:00'))
    assert changed.ok
    replies=[r for r in read('organizer') if r['person_id']=='attendee']
    assert [r['status'] for r in replies]==['needs_action','accepted','accepted']
    assert replies[0]['response_version']!=replies[0]['invitation_version']
    assert replies[1]['start_at']=='2026-10-09T10:00:00+08:00'
    saved=w.snapshot();w.restore(saved);assert read('organizer')==read('attendee')


def test_only_one_occurrence_cancelled_and_snapshot_restores_actual_sharing():
    w=world();m=create(w)
    r=command(w,'calendar.meeting.change',dict(meeting_id='weekly',expected_revision=m['revision'],occurrence_id='2',scope='this',cancel=True,start_local='',end_local=''))
    assert r.ok,r.result
    assert [o['cancelled'] for o in r.result['occurrences']]==[False,True,False]
    restored=world();restored.restore(w.snapshot())
    assert [e['status'] for e in restored.get_system('calendar').get_calendar('attendee')]==['tentative','cancelled','tentative']


def test_freebusy_requires_sharing_and_hides_private_event_title():
    w=world();create(w)
    service=w.get_system('calendar');p=dict(person_id='organizer',start_at='2026-10-01T00:00:00+08:00',end_at='2026-11-01T00:00:00+08:00')
    before=deepcopy(service.snapshot())
    assert service._query_busy(p,'outsider','calendar:user:organizer',{})['shared'] is False
    assert service.snapshot()==before
    assert command(w,'calendar.sharing.set',dict(person_id='outsider',level='busy')).ok
    busy=service._query_busy(p,'outsider','calendar:user:organizer',{})
    assert busy['shared'] and {e['title'] for e in busy['events']}=={'忙碌'}
    assert command(w,'calendar.sharing.set',dict(person_id='outsider',level='none')).ok
    assert service._query_busy(p,'outsider','calendar:user:organizer',{})['events']==[]


def test_weekly_local_time_survives_dst_and_invalid_wall_time_rejects():
    w=world();m=create(w,timezone='Europe/London',start_local='2026-10-19T10:00:00',end_local='2026-10-19T11:00:00')
    assert m['occurrences'][0]['start_at'].endswith('+01:00')
    assert m['occurrences'][1]['start_at'].endswith('+00:00')
    assert all('T10:00:00' in o['start_at'] for o in m['occurrences'])
    p=dict(meeting_id='bad-time',expected_revision=0,title='客户会议',location='',notes='',timezone='Europe/London',all_day=False,
        start_local='2027-03-28T01:30:00',end_local='2027-03-28T02:30:00',repeat=dict(frequency='none',interval=1,count=1),attendees=[])
    r=command(w,'calendar.meeting.save',p)
    assert not r.ok and r.error_code=='calendar_time_missing'
    assert 'bad-time' not in w.get_system('calendar').meetings


def test_old_invitation_cannot_override_new_time():
    w=world();m=create(w)
    r=command(w,'calendar.meeting.change',dict(meeting_id='weekly',expected_revision=m['revision'],occurrence_id='1',scope='following',cancel=False,start_local='2026-10-02T11:00:00',end_local='2026-10-02T12:00:00'))
    assert r.ok,r.result
    r=command(w,'calendar.meeting.respond',dict(meeting_id='weekly',expected_revision=r.result['revision'],invitation_version=1,occurrence_id='',response='accepted',comment='',proposed_start='',proposed_end=''),'attendee')
    assert not r.ok and r.error_code=='meeting_superseded'
    assert w.kernel.status=='RUNNING'


def test_monthly_count_counts_occurrences_and_single_response_preserves_others():
    w=world();m=create(w,start_local='2026-10-31T10:00:00',end_local='2026-10-31T11:00:00',repeat=dict(frequency='monthly',interval=1,count=3))
    assert [o['start_at'][:10] for o in m['occurrences']]==['2026-10-31','2026-12-31','2027-01-31']
    r=command(w,'calendar.meeting.respond',dict(meeting_id=m['meeting_id'],expected_revision=m['revision'],invitation_version=1,occurrence_id='2',response='accepted',comment='',proposed_start='',proposed_end=''),'attendee')
    assert r.ok
    assert [e['status'] for e in w.get_system('calendar').get_calendar('attendee')]==['tentative','confirmed','tentative']
    revisions=[e['revision'] for e in w.get_system('calendar').get_calendar('attendee')]
    r=command(w,'calendar.meeting.change',dict(meeting_id=m['meeting_id'],expected_revision=r.result['revision'],occurrence_id='1',scope='this',cancel=False,start_local='2026-10-31T11:00:00',end_local='2026-10-31T12:00:00'))
    assert r.ok
    assert w.get_system('calendar').get_calendar('attendee')[1]['revision']==revisions[1]
    assert [e['status'] for e in w.get_system('calendar').get_calendar('attendee')]==['tentative','confirmed','tentative']


def test_personal_reminder_override_survives_other_attendee_reply():
    w=world();m=create(w);calendar=w.get_system('calendar');first=calendar.get_calendar('organizer')[0]
    r=command(w,'calendar.event.reminder',dict(event_id=first['event_id'],expected_revision=first['revision'],reminder_minutes=60))
    assert r.ok
    assert command(w,'calendar.meeting.respond',dict(meeting_id=m['meeting_id'],expected_revision=m['revision'],invitation_version=1,occurrence_id='',response='accepted',comment='',proposed_start='',proposed_end=''),'attendee').ok
    assert calendar.get_calendar('organizer')[0]['reminder_minutes']==60
    response=calendar._query_time({'local':'2026-11-01T09:00:00','timezone':'America/New_York'},'organizer','calendar:user:organizer',{})
    assert response['instant']=='2026-11-01T09:00:00-05:00'
