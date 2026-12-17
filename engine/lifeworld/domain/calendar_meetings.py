"""Organizer authority, recurring wall-clock time, RSVP and limited free/busy."""
from calendar import monthrange
from copy import deepcopy
from hashlib import sha256
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from ..core.events import Event
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected
from ..core.business_truth import BusinessRecordContract, BusinessProjection, STATELESS_LIFECYCLE, scalar_field

ATTENDANCE_FIELDS=dict(attendance_id='identifier',meeting_id='identifier',occurrence_id='identifier',person_id='identifier',organizer_id='identifier',start_at='text',end_at='text',status='text',invitation_version='integer',response_version='integer',cancelled='boolean')
ATTENDANCE_RECORD=BusinessRecordContract('calendar.meeting_attendance','attendance_id',
    tuple(scalar_field(name,'scalar.'+kind) for name,kind in sorted(ATTENDANCE_FIELDS.items())),
    STATELESS_LIFECYCLE,(BusinessProjection('calendar.meeting.attendance.list','attendance[]',tuple(sorted(ATTENDANCE_FIELDS))),))


def local_time(value,zone):
    try:
        tz=ZoneInfo(zone);naive=datetime.fromisoformat(value)
    except (ValueError,TypeError,ZoneInfoNotFoundError) as error:
        raise CommandRejected('calendar_time_invalid','请选择有效日期、时间和时区。') from error
    if naive.tzinfo is not None:
        raise CommandRejected('calendar_time_invalid','当地时间须与所选时区分别提供。')
    a=naive.replace(tzinfo=tz,fold=0);b=naive.replace(tzinfo=tz,fold=1)
    if a.astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None)!=naive:
        raise CommandRejected('calendar_time_missing','夏令时切换使这个当地时间不存在，请选择其他时间。')
    if a.utcoffset()!=b.utcoffset():
        raise CommandRejected('calendar_time_ambiguous','夏令时切换使这个当地时间出现两次，请选择明确的其他时段。')
    return a


def expand(start,end,zone,repeat,all_day):
    first=local_time(start,zone);last=local_time(end,zone)
    if last.astimezone(timezone.utc)<=first.astimezone(timezone.utc):
        raise CommandRejected('calendar_time_invalid','结束时间应晚于开始时间。')
    if all_day and (first.time()!=datetime.min.time() or last.time()!=datetime.min.time()):
        raise CommandRejected('calendar_all_day','全天安排请选择日期，结束日期为最后一天的次日。')
    if repeat['frequency']=='none' and repeat['count']!=1:
        raise CommandRejected('calendar_repeat_invalid','不重复的安排只能有一次。')
    result=[]
    index = -1
    while len(result) < repeat['count']:
        index += 1
        step=index*repeat['interval'];kind=repeat['frequency']
        values=[]
        for moment in (first,last):
            naive=moment.replace(tzinfo=None)
            if kind=='daily':naive+=timedelta(days=step)
            elif kind=='weekly':naive+=timedelta(weeks=step)
            elif kind=='monthly':
                month=moment.year*12+moment.month-1+step;year,newmonth=divmod(month,12);newmonth+=1
                # A monthly meeting on the 31st skips months without that date.
                if moment.day>monthrange(year,newmonth)[1]:values=[];break
                naive=naive.replace(year=year,month=newmonth)
            values.append(local_time(naive.isoformat(),zone))
        if not values:continue
        if values[1].astimezone(timezone.utc)<=values[0].astimezone(timezone.utc):
            raise CommandRejected('calendar_time_invalid','重复安排在时区切换后没有有效时长。')
        result.append(dict(occurrence_id=str(len(result)+1),start_at=values[0].isoformat(),end_at=values[1].isoformat(),cancelled=False))
    return result


class MeetingsMixin:
    def register_meetings(self):
        self.meetings={};self.shares={}
        registry=self.ctx.kernel.registry
        for name,handler in [('calendar.meeting.save',self._plan_meeting_save),('calendar.meeting.respond',self._plan_meeting_respond),
            ('calendar.meeting.change',self._plan_meeting_change),('calendar.sharing.set',self._plan_sharing)]:registry.register_command(name,handler)
        registry.register_query('calendar.meetings.list',self._query_meetings)
        registry.register_query('calendar.meeting.attendance.list',self._query_attendance)
        registry.register_query('calendar.sharing.list',self._query_shares)
        registry.register_query('calendar.busy.read',self._query_busy)
        registry.register_query('calendar.time.resolve',self._query_time)
        self.ctx.bus.subscribe('CalendarMeetingChanged',self._on_meeting,subscriber_name=self.name,priority=20)
        self.ctx.bus.subscribe('CalendarSharingChanged',self._on_sharing,subscriber_name=self.name,priority=20)

    def _on_meeting(self,event):self.meetings[event.payload['meeting']['meeting_id']]=deepcopy(event.payload['meeting'])
    def _on_sharing(self,event):
        p=event.payload;self.shares.setdefault(p['owner_id'],{})[p['person_id']]=p['level']

    def _query_attendance(self,payload,actor_ref,resource_ref,constraints):
        if resource_ref!='calendar:user:'+actor_ref:
            raise CommandRejected('calendar_scope_violation','calendar resource does not match actor')
        rows=[]
        for key,m in sorted(self.meetings.items()):
            if not any(a['person_id']==actor_ref for a in m['attendees']):continue
            for occurrence in m['occurrences']:
                for attendee in m['attendees']:
                    reply=next(r for r in attendee['occurrence_responses'] if r['occurrence_id']==occurrence['occurrence_id'])
                    rows.append(dict(attendance_id=sha256((key+'\x1f'+occurrence['occurrence_id']+'\x1f'+attendee['person_id']).encode()).hexdigest(),
                        meeting_id=key,occurrence_id=occurrence['occurrence_id'],person_id=attendee['person_id'],organizer_id=m['organizer_id'],
                        start_at=occurrence['start_at'],end_at=occurrence['end_at'],status=reply['status'],invitation_version=m['invitation_version'],
                        response_version=reply['response_version'],cancelled=occurrence['cancelled'] or m['status']=='cancelled'))
        return {'attendance':rows}

    def _meeting(self,command,organizer=False):
        p=command.payload;m=self.meetings.get(p['meeting_id'])
        if not m or (organizer and m['organizer_id']!=command.actor_ref) or not any(a['person_id']==command.actor_ref for a in m['attendees']):
            raise CommandRejected('meeting_forbidden','您没有修改这场会议的权限。')
        if p['expected_revision']!=m['revision']:
            raise CommandRejected('meeting_revision_conflict','会议已有更新，请刷新核对。')
        return deepcopy(m)

    def _plan_meeting_save(self,command):
        p=command.payload;old=self.meetings.get(p['meeting_id'])
        if not p['title'].strip():raise CommandRejected('meeting_title_required','请填写会议或日程标题。')
        if old:
            self._meeting(command,True)
            if old['status']=='cancelled':raise CommandRejected('meeting_cancelled','已取消的会议不能重新发送，请另建邀请。')
        elif p['expected_revision']!=0:
            raise CommandRejected('meeting_not_found','未找到这场会议。')
        attendees=deepcopy(p['attendees'])
        if len({a['person_id'] for a in attendees})!=len(attendees) or len(attendees)>50:
            raise CommandRejected('meeting_attendees_invalid','请勿重复添加参与者；每场会议最多50人。')
        if not any(a['person_id']==command.actor_ref for a in attendees):attendees.insert(0,{'person_id':command.actor_ref,'required':True})
        if len(attendees)>50:raise CommandRejected('meeting_attendees_invalid','含组织者在内，每场会议最多50人。')
        occurrences=expand(p['start_local'],p['end_local'],p['timezone'],p['repeat'],p['all_day'])
        if any(self._seconds(o['start_at'],'start_at')<0 for o in occurrences):
            raise CommandRejected('calendar_time_invalid','会议时间早于当前日历的起始日期。')
        version=(old['invitation_version'] if old else 0)+1
        m=dict(meeting_id=p['meeting_id'],organizer_id=command.actor_ref,title=p['title'].strip(),location=p['location'],notes=p['notes'],
            timezone=p['timezone'],all_day=p['all_day'],repeat=deepcopy(p['repeat']),occurrences=occurrences,
            attendees=[{**a,'status':'accepted' if a['person_id']==command.actor_ref else 'needs_action','comment':'','proposed_start':'','proposed_end':'','response_version':version if a['person_id']==command.actor_ref else 0,
                'occurrence_responses':[dict(occurrence_id=o['occurrence_id'],status='accepted' if a['person_id']==command.actor_ref else 'needs_action',response_version=version if a['person_id']==command.actor_ref else 0,comment='') for o in occurrences]} for a in attendees],
            revision=(old['revision'] if old else 0)+1,invitation_version=version,status='scheduled',updated_at=self.ctx.clock.iso())
        return self._meeting_plan(command,m,old)

    def _plan_meeting_respond(self,command):
        p=command.payload;m=self._meeting(command)
        if m['status']=='cancelled' or p['invitation_version']!=m['invitation_version']:
            raise CommandRejected('meeting_superseded','这份邀请已失效，请查看最新安排。')
        if command.actor_ref==m['organizer_id']:
            raise CommandRejected('meeting_organizer','您是组织者，请通过修改或取消会议更新安排。')
        if p['response']=='proposed':
            proposed_start=local_time(p['proposed_start'],m['timezone']).isoformat()
            proposed_end=local_time(p['proposed_end'],m['timezone']).isoformat()
            if self._seconds(proposed_end,'proposed_end')<=self._seconds(proposed_start,'proposed_start'):
                raise CommandRejected('calendar_time_invalid','建议的新时间范围无效。')
        elif p['proposed_start'] or p['proposed_end']:
            raise CommandRejected('meeting_proposal_invalid','只有建议新时间时需要填写候选时段。')
        else:proposed_start=proposed_end=''
        old=deepcopy(m)
        target_ids={o['occurrence_id'] for o in m['occurrences'] if not o['cancelled'] and (not p['occurrence_id'] or o['occurrence_id']==p['occurrence_id'])}
        if not target_ids:raise CommandRejected('meeting_occurrence_not_found','请选择仍有效的一次或整个系列。')
        for a in m['attendees']:
            if a['person_id']==command.actor_ref:
                for response in a['occurrence_responses']:
                    if response['occurrence_id'] in target_ids:response.update(status=p['response'],comment=p['comment'],response_version=m['invitation_version'])
                statuses={r['status'] for r in a['occurrence_responses'] if any(o['occurrence_id']==r['occurrence_id'] and not o['cancelled'] for o in m['occurrences'])}
                a.update(status=next(iter(statuses)) if len(statuses)==1 else 'mixed',comment=p['comment'],proposed_start=proposed_start,proposed_end=proposed_end,response_version=m['invitation_version'])
        m.update(revision=m['revision']+1,updated_at=self.ctx.clock.iso())
        return self._meeting_plan(command,m,old,people={command.actor_ref})

    def _plan_meeting_change(self,command):
        p=command.payload;m=self._meeting(command,True);old=deepcopy(m)
        if m['status']=='cancelled':raise CommandRejected('meeting_cancelled','会议已取消。')
        selected=next((i for i,o in enumerate(m['occurrences']) if o['occurrence_id']==p['occurrence_id']),None)
        if selected is None:raise CommandRejected('meeting_occurrence_not_found','未找到这一次安排。')
        targets=[selected] if p['scope']=='this' else list(range(selected,len(m['occurrences']))) if p['scope']=='following' else list(range(len(m['occurrences'])))
        if not p['cancel']:
            first=expand(p['start_local'],p['end_local'],m['timezone'],{'frequency':'none','interval':1,'count':1},m['all_day'])[0]
            old_local=datetime.fromisoformat(m['occurrences'][selected]['start_at']).astimezone(ZoneInfo(m['timezone'])).replace(tzinfo=None)
            delta=datetime.fromisoformat(p['start_local'])-old_local
            duration=datetime.fromisoformat(p['end_local'])-datetime.fromisoformat(p['start_local'])
            for i in targets:
                original=datetime.fromisoformat(m['occurrences'][i]['start_at']).astimezone(ZoneInfo(m['timezone'])).replace(tzinfo=None)
                start=local_time((original+delta).isoformat(),m['timezone']);end=local_time((original+delta+duration).isoformat(),m['timezone'])
                if self._seconds(start.isoformat(),'start_at')<0:raise CommandRejected('calendar_time_invalid','新的会议时间无效。')
                m['occurrences'][i].update(start_at=start.isoformat(),end_at=end.isoformat())
        else:
            for i in targets:m['occurrences'][i]['cancelled']=True
        m.update(revision=m['revision']+1,invitation_version=m['invitation_version']+1,
            status='cancelled' if all(o['cancelled'] for o in m['occurrences']) else 'scheduled',updated_at=self.ctx.clock.iso())
        # Existing replies remain as history; the new invitation marks their scope stale.
        if not p['cancel']:
            for a in m['attendees']:
                if a['person_id']!=m['organizer_id']:
                    target_ids={m['occurrences'][i]['occurrence_id'] for i in targets}
                    for response in a['occurrence_responses']:
                        if response['occurrence_id'] in target_ids:response['status']='needs_action'
                    statuses={r['status'] for r in a['occurrence_responses']}
                    a['status']=next(iter(statuses)) if len(statuses)==1 else 'mixed'
        return self._meeting_plan(command,m,old)

    def _meeting_plan(self,command,meeting,old,people=None):
        events=[Event('CalendarMeetingChanged',{'meeting':meeting,'user':meeting['organizer_id']},command.source,'system')];schedules=[];refs=[]
        users={a['person_id'] for a in meeting['attendees']}|({a['person_id'] for a in old['attendees']} if old else set())
        for user in users:
            if people is not None and user not in people:continue
            attendee=next((a for a in meeting['attendees'] if a['person_id']==user),None)
            new_ids=set()
            for occurrence in meeting['occurrences']:
                eid=meeting['meeting_id']+':'+occurrence['occurrence_id'];new_ids.add(eid);prior=self._event(user,eid)
                response=next((r['status'] for r in attendee['occurrence_responses'] if r['occurrence_id']==occurrence['occurrence_id']), 'needs_action') if attendee else 'declined'
                status='cancelled' if occurrence['cancelled'] or attendee is None or response=='declined' else 'confirmed' if response=='accepted' else 'tentative'
                record=dict(event_id=eid,title=meeting['title'],start_sec=self._seconds(occurrence['start_at'],'start_at'),
                    end_sec=self._seconds(occurrence['end_at'],'end_at'),start_at=occurrence['start_at'],end_at=occurrence['end_at'],
                    location=meeting['location'],notes=meeting['notes'],reminder_minutes=prior['reminder_minutes'] if prior else 15,kind='meeting',status=status,
                    revision=(prior['revision'] if prior else 0)+1,source_meeting_id=meeting['meeting_id'],
                    occurrence_id=occurrence['occurrence_id'],timezone=meeting['timezone'],all_day=meeting['all_day'])
                if prior and all(prior.get(k)==v for k,v in record.items() if k!='revision'):
                    continue
                if prior and prior.get('reminded_revision')==prior['revision'] and prior['start_sec']==record['start_sec'] and prior['status']!='cancelled':
                    record['reminded_revision']=record['revision']
                event_type='CalendarEventCancelled' if status=='cancelled' else 'CalendarEventUpdated' if prior else 'CalendarEventCreated'
                events.append(Event(event_type,{**record,'user':user},command.source,'system'))
                schedules.extend(self._reminder_schedule(user,record))
            for prior in self.calendars.get(user,[]):
                if prior.get('source_meeting_id')==meeting['meeting_id'] and prior['event_id'] not in new_ids and prior['status']!='cancelled':
                    events.append(Event('CalendarEventCancelled',{**prior,'user':user,'status':'cancelled','revision':prior['revision']+1},command.source,'system'))
            refs.append('calendar:user:'+user)
        return CommandPlan(deepcopy(meeting),tuple(events),schedules=tuple(schedules),changed_refs=tuple(refs))

    def _query_meetings(self,payload,actor_ref,resource_ref,constraints):
        if resource_ref!='calendar:user:'+actor_ref:raise CommandRejected('calendar_scope_violation','日历账户不匹配。')
        return {'meetings':[deepcopy(m) for m in self.meetings.values() if any(a['person_id']==actor_ref for a in m['attendees'])]}

    def _query_time(self,payload,actor_ref,resource_ref,constraints):
        if resource_ref!='calendar:user:'+actor_ref:raise CommandRejected('calendar_scope_violation','日历账户不匹配。')
        return {'instant':local_time(payload['local'],payload['timezone']).isoformat()}

    def _plan_sharing(self,command):
        p=command.payload
        if p['person_id']==command.actor_ref:raise CommandRejected('calendar_sharing_self','无需向自己共享日历。')
        result=dict(owner_id=command.actor_ref,person_id=p['person_id'],level=p['level'])
        return CommandPlan(result,(Event('CalendarSharingChanged',result,command.source,'system'),),changed_refs=('calendar:user:'+command.actor_ref,))

    def _query_shares(self,payload,actor_ref,resource_ref,constraints):
        if resource_ref!='calendar:user:'+actor_ref:raise CommandRejected('calendar_scope_violation','日历账户不匹配。')
        return {'shares':[dict(owner_id=actor_ref,person_id=p,level=l) for p,l in self.shares.get(actor_ref,{}).items()]}

    def _query_busy(self,payload,actor_ref,resource_ref,constraints):
        person=payload['person_id']
        if resource_ref!='calendar:user:'+person:raise CommandRejected('calendar_scope_violation','日历账户不匹配。')
        start=self._seconds(payload['start_at'],'start_at');end=self._seconds(payload['end_at'],'end_at')
        if end<=start or end-start>366*86400:raise CommandRejected('calendar_time_invalid','请选择一年以内的有效查询范围。')
        level='details' if person==actor_ref else self.shares.get(person,{}).get(actor_ref,'none')
        return dict(person_id=person,shared=level!='none',level=level,updated_at=self.ctx.clock.iso(),events=[] if level=='none' else [
            dict(start_at=self.ctx.clock.iso_at(e['start_sec']),end_at=self.ctx.clock.iso_at(e['end_sec']),
                 title=e['title'] if level=='details' else '忙碌',status=e.get('status','confirmed'))
            for e in self.calendars.get(person,[]) if e.get('status')!='cancelled' and e['start_sec']<end and e['end_sec']>start])
