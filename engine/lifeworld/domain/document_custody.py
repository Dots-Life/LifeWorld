"""Exclusive physical custody with two-party handover at a real common place.

A registered PDF is not a paper item. A paper item remains with its current
holder until a named recipient accepts an unexpired handover while co-located.
No issuer, sender, app, or front desk can assert the recipient's acceptance.
"""
from copy import deepcopy
from datetime import timedelta
from ..core.events import Event
from ..kernel import CommandPlan, CommandRejected


class CustodyMixin:
    def register_custody(self):
        self.physical={}
        r=self.ctx.kernel.registry
        r.register_command('document.physical.register',self._plan_physical)
        r.register_command('document.custody.offer',self._plan_custody_offer)
        r.register_command('document.custody.cancel',self._plan_custody_cancel)
        r.register_command('document.custody.accept',self._plan_custody_accept)
        r.register_query('document.physical.read',self._query_physical)
        r.register_query('document.physical.list',self._list_physical)
        for kind in ['DocumentPhysicalRegistered','DocumentCustodyChanged']:
            self.ctx.bus.subscribe(kind,self._on_physical,subscriber_name=self.name,priority=5)

    def _on_physical(self,event):
        p=event.payload['record'];self.physical[p['physical_id']]=deepcopy(p)

    def _physical_view(self,p):
        doc=self.documents[p['document_id']]
        return {**deepcopy(p),'document_valid':self.valid(p['document_id']),'document_current':doc['version']==p['document_version']}

    def _physical_visible(self,p,actor):
        return actor in {p['owner_ref'],p['holder_ref'],p['offer']['recipient_ref']}

    def _query_physical(self,payload,actor_ref,resource_ref,constraints):
        p=self.physical.get(payload['physical_id'])
        return {'physical':self._physical_view(p) if p and self._physical_visible(p,actor_ref) else None}

    def _list_physical(self,payload,actor_ref,resource_ref,constraints):
        offset=payload['offset']
        if type(offset) is not int or offset<0:raise CommandRejected('page_invalid','请重新打开材料列表。')
        rows=[p for _,p in sorted(self.physical.items()) if self._physical_visible(p,actor_ref)]
        return dict(physical=[self._physical_view(p) for p in rows[offset:offset+25]],next_offset=offset+25 if len(rows)>offset+25 else -1)

    def _holder_place(self,ref):
        if ref.startswith('organization:'):
            org=self.ctx.get_system('organizations').get(ref) if self.ctx.has_system('organizations') else None
            return org.get('place_id','') if org else ''
        if not self.ctx.has_system('spatial'):return ''
        return self.ctx.get_system('spatial').location_of(ref) or ''

    def _physical_plan(self,command,p,kind='DocumentCustodyChanged'):
        return CommandPlan(self._physical_view(p),(Event(kind,{'record':p},command.source,'system'),),changed_refs=('physical-document:'+p['physical_id'],'document:'+p['document_id']))

    def _plan_physical(self,command):
        p=command.payload;doc=self.documents.get(p['document_id']);version=self.versions.get(p['document_id'],{}).get(str(p['document_version']))
        if not doc or not version or doc['issuer_ref']!=command.actor_ref:
            raise CommandRejected('physical_issuer','只有材料签发机构可以登记其制作的实物。')
        if not command.actor_ref.startswith('organization:') or not self._holder_place(command.actor_ref):
            raise CommandRejected('physical_producer','制作机构须有登记的交付地点。')
        if p['physical_id'] in self.physical or not version.get('file') or not self.valid(p['document_id']) or p['document_version']!=doc['version']:
            raise CommandRejected('physical_document_invalid','请核对实物编号及本次材料的有效版本。')
        if p['kind']=='original' and (p['quantity']!=1 or any(x['document_id']==p['document_id'] and x['document_version']==p['document_version'] and x['kind']=='original' for x in self.physical.values())):
            raise CommandRejected('original_exists','同一材料版本只能签发一件原件。')
        place=self._holder_place(command.actor_ref)
        record={**deepcopy(p),'producer_ref':command.actor_ref,'owner_ref':doc['owner_ref'],'holder_ref':command.actor_ref,'created_at':self.ctx.clock.iso(),'revision':1,'offer':dict(recipient_ref='',expires_at='',reason=''),
            'history':[dict(from_ref='',to_ref=command.actor_ref,at=self.ctx.clock.iso(),place_id=place,reason='制作完成')]}
        return self._physical_plan(command,record,'DocumentPhysicalRegistered')

    def _physical_edit(self,command):
        p=self.physical.get(command.payload['physical_id'])
        if not p or not self._physical_visible(p,command.actor_ref):raise CommandRejected('physical_not_found','未找到这份实物材料。')
        if p['revision']!=command.payload['expected_revision']:raise CommandRejected('custody_conflict','交接记录已有更新，请重新核对。')
        return deepcopy(p)

    def _plan_custody_offer(self,command):
        p=self._physical_edit(command);a=command.payload
        if p['holder_ref']!=command.actor_ref:raise CommandRejected('custody_holder','仅当前保管方可以发起交接。')
        if a['recipient_ref']==command.actor_ref or not self._holder_place(a['recipient_ref']):raise CommandRejected('custody_recipient','请核对接收人的身份及当前位置。')
        try:until=self.ctx.clock.parse_datetime(a['expires_at'],label='handover.expires_at')
        except ValueError as error:raise CommandRejected('custody_expiry','请核对交接有效时间。') from error
        if not self.ctx.clock.now()<until<=self.ctx.clock.now()+timedelta(days=7):raise CommandRejected('custody_expiry','交接有效时间须在未来七天内。')
        p['offer']=dict(recipient_ref=a['recipient_ref'],expires_at=until.isoformat(),reason=a['reason']);p['revision']+=1
        return self._physical_plan(command,p)

    def _plan_custody_cancel(self,command):
        p=self._physical_edit(command)
        if p['holder_ref']!=command.actor_ref:raise CommandRejected('custody_holder','仅当前保管方可以撤回交接。')
        p['offer']=dict(recipient_ref='',expires_at='',reason='');p['revision']+=1
        return self._physical_plan(command,p)

    def _plan_custody_accept(self,command):
        p=self._physical_edit(command);offer=p['offer']
        if command.actor_ref!=offer['recipient_ref'] or not offer['expires_at'] or self.ctx.clock.now()>=self.ctx.clock.parse_datetime(offer['expires_at'],label='handover.expires_at'):
            raise CommandRejected('handover_unavailable','未找到向您的有效交接，请与交付方核对。')
        place=self._holder_place(command.actor_ref)
        if not place or place!=self._holder_place(p['holder_ref']):raise CommandRejected('handover_not_present','交付方与接收方须在同一地点核对并交接。')
        p['history'].append(dict(from_ref=p['holder_ref'],to_ref=command.actor_ref,at=self.ctx.clock.iso(),place_id=place,reason=offer['reason']))
        p['holder_ref']=command.actor_ref;p['offer']=dict(recipient_ref='',expires_at='',reason='');p['revision']+=1
        return self._physical_plan(command,p)
