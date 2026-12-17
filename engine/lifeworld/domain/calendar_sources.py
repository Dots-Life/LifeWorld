"""Institution-owned calendar updates, shown only after recipient subscription."""
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from ..core.events import Event
from ..kernel import CommandPlan, CommandRejected
from ..core.calendar_contracts import SOURCE_CONTENT


class SourcesMixin:
    def register_sources(self):
        self.sources={}
        registry=self.ctx.kernel.registry
        registry.register_command('calendar.source.publish',self._plan_source_publish)
        registry.register_command('calendar.source.subscribe',self._plan_source_subscribe)
        registry.register_query('calendar.source.read',self._query_source)
        self.ctx.bus.subscribe('CalendarSourceChanged',self._on_source,subscriber_name=self.name,priority=20)

    def _on_source(self,event):
        value=event.payload['record'];self.sources[value['source_id']]=deepcopy(value)

    def _plan_source_publish(self,command):
        p=command.payload;old=self.sources.get(p['source_id'])
        provider=command.actor_ref
        if not provider.startswith('organization:') or not self.ctx.get_system('organizations').get(provider):
            raise CommandRejected('calendar_source_provider','只有登记的服务机构可以发布来源安排。')
        if old and (old['provider_id']!=provider or old['owner_id']!=p['owner_id']):
            raise CommandRejected('calendar_source_forbidden','来源机构和收件人不能更改。')
        if p['expected_revision']!=(old['revision'] if old else 0):
            raise CommandRejected('calendar_source_conflict','来源安排已有更新，请读取最新版本。')
        try:
            a=datetime.fromisoformat(p['start_at']);b=datetime.fromisoformat(p['end_at']);zone=ZoneInfo(p['timezone'])
            if a.tzinfo is None or b.tzinfo is None or b<=a:raise ValueError()
            if p['all_day'] and any(t.astimezone(zone).hour or t.astimezone(zone).minute or t.astimezone(zone).second or t.astimezone(zone).microsecond for t in (a,b)):raise ValueError()
        except (ValueError,TypeError,ZoneInfoNotFoundError) as error:
            raise CommandRejected('calendar_source_time','请检查来源安排的日期、时区和起止时间。') from error
        if not p['title'].strip() or self._seconds(p['start_at'],'start_at')<0:
            raise CommandRejected('calendar_source_time','来源安排的标题或日期无效。')
        record={k:deepcopy(p[k]) for k in SOURCE_CONTENT['properties']}
        record.update(provider_id=provider,revision=(old['revision'] if old else 0)+1,
            subscribed=old['subscribed'] if old else False,subscription_revision=old['subscription_revision'] if old else 0,
            updated_at=self.ctx.clock.iso())
        return self._source_plan(command,record)

    def _query_source(self,payload,actor_ref,resource_ref,constraints):
        r=self.sources.get(payload['source_id'])
        if not r or actor_ref not in {r['owner_id'],r['provider_id']}:return {'source':None}
        return {'source':deepcopy(r)}

    def _plan_source_subscribe(self,command):
        p=command.payload;r=self.sources.get(p['source_id'])
        if not r or r['owner_id']!=command.actor_ref:
            raise CommandRejected('calendar_source_forbidden','您没有这条来源安排。')
        if p['expected_revision']!=r['revision'] or p['expected_subscription_revision']!=r['subscription_revision']:
            raise CommandRejected('calendar_source_conflict','来源安排已有更新，请刷新后核对。')
        if p['subscribe'] and r['status']=='cancelled':
            raise CommandRejected('calendar_source_cancelled','来源安排已取消，不能重新添加。')
        if r['subscribed']==p['subscribe']:return CommandPlan(deepcopy(r))
        r=deepcopy(r);r.update(subscribed=p['subscribe'],subscription_revision=r['subscription_revision']+1)
        return self._source_plan(command,r)

    def _source_plan(self,command,record):
        user=record['owner_id'];sid=record['source_id']
        eid='source:'+sha256(sid.encode()).hexdigest()[:32];prior=self._event(user,eid)
        if prior and prior.get('source_service_id')!=sid:
            raise CommandRejected('calendar_event_conflict','日历中存在相同标识的其他安排。')
        events=[Event('CalendarSourceChanged',{'record':record},command.source,'system')];schedules=()
        if record['subscribed'] or prior:
            status=record['status'] if record['subscribed'] else 'cancelled'
            projection=dict(event_id=eid,source_service_id=sid,title=record['title'],
                start_sec=self._seconds(record['start_at'],'start_at'),end_sec=self._seconds(record['end_at'],'end_at'),
                start_at=record['start_at'],end_at=record['end_at'],timezone=record['timezone'],all_day=record['all_day'],
                location=record['location'],notes=record['notes'],status=status,kind='external',
                revision=(prior['revision'] if prior else 0)+1,reminder_minutes=prior['reminder_minutes'] if prior else 15)
            if not prior or any(prior.get(k)!=v for k,v in projection.items() if k!='revision'):
                if prior and prior.get('reminded_revision')==prior['revision'] and prior['start_sec']==projection['start_sec'] and prior['status']!='cancelled':
                    projection['reminded_revision']=projection['revision']
                kind='CalendarEventCancelled' if status=='cancelled' else 'CalendarEventUpdated' if prior else 'CalendarEventCreated'
                events.append(Event(kind,{**projection,'user':user},command.source,'system'))
                schedules=self._reminder_schedule(user,projection)
        return CommandPlan(deepcopy(record),tuple(events),schedules=schedules,changed_refs=('calendar-source:'+sid,'calendar:user:'+user))
