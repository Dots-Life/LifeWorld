"""Public calendar invitations and sharing, owned by the calendar domain."""
from ..authoring.schema import object_schema, array_schema, nullable
S={'type':'string'}
ID={'type':'string','minLength':1,'maxLength':200}
I={'type':'integer'}
B={'type':'boolean'}


def obj(**fields):return object_schema(fields,list(fields))
def arr(item):return array_schema(item,maximum=300)
def enum(*values):return {'type':'string','enum':list(values)}

PERSON=obj(person_id=ID,required=B)
OCCURRENCE_REPLY=obj(occurrence_id=ID,status=S,response_version=I,comment=S)
REPLY=obj(person_id=ID,required=B,status=S,comment=S,proposed_start=S,proposed_end=S,response_version=I,
          occurrence_responses=arr(OCCURRENCE_REPLY))
REPEAT=obj(frequency=enum('none','daily','weekly','monthly'),interval={'type':'integer','minimum':1,'maximum':12},
           count={'type':'integer','minimum':1,'maximum':104})
OCCURRENCE=obj(occurrence_id=ID,start_at=S,end_at=S,cancelled=B)
MEETING=obj(meeting_id=ID,organizer_id=ID,title=S,location=S,notes=S,timezone=ID,all_day=B,
    repeat=REPEAT,occurrences=arr(OCCURRENCE),attendees=arr(REPLY),revision=I,invitation_version=I,status=S,updated_at=S)
SAVE=obj(meeting_id=ID,expected_revision=I,title=ID,location=S,notes=S,timezone=ID,all_day=B,
    start_local=ID,end_local=ID,repeat=REPEAT,attendees=arr(PERSON))
RESPOND=obj(meeting_id=ID,expected_revision=I,invitation_version=I,occurrence_id=S,
    response=enum('accepted','tentative','declined','proposed'),comment=S,proposed_start=S,proposed_end=S)
CHANGE=obj(meeting_id=ID,expected_revision=I,occurrence_id=ID,scope=enum('this','following','all'),
    cancel=B,start_local=S,end_local=S)
SHARE=obj(person_id=ID,level=enum('none','busy','details'))
BUSY_INPUT=obj(person_id=ID,start_at=ID,end_at=ID)
BUSY_ENTRY=obj(start_at=S,end_at=S,title=S,status=S)
BUSY_OUTPUT=obj(person_id=ID,shared=B,level=S,updated_at=S,events=arr(BUSY_ENTRY))
SHARING=obj(owner_id=ID,person_id=ID,level=S)
ATTENDANCE=obj(attendance_id=ID,meeting_id=ID,occurrence_id=ID,person_id=ID,
    organizer_id=ID,start_at=S,end_at=S,status=S,invitation_version=I,response_version=I,cancelled=B)
CONTRACTS={
 'calendar.time.resolve':('query',obj(local=ID,timezone=ID),obj(instant=S)),
 'calendar.meetings.list':('query',obj(),obj(meetings=arr(MEETING))),
 'calendar.meeting.attendance.list':('query',obj(),obj(attendance={'type':'array','items':ATTENDANCE})),
 'calendar.meeting.save':('command',SAVE,MEETING),
 'calendar.meeting.respond':('command',RESPOND,MEETING),
 'calendar.meeting.change':('command',CHANGE,MEETING),
 'calendar.sharing.set':('command',SHARE,SHARING),
 'calendar.sharing.list':('query',obj(),obj(shares=arr(SHARING))),
 'calendar.busy.read':('query',BUSY_INPUT,BUSY_OUTPUT),
}

SOURCE_CONTENT=obj(source_id=ID,owner_id=ID,title=ID,start_at=ID,end_at=ID,
    timezone=ID,all_day=B,location=S,notes=S,status=enum('confirmed','cancelled'))
SOURCE=obj(**SOURCE_CONTENT['properties'],provider_id=ID,revision=I,
    subscribed=B,subscription_revision=I,updated_at=S)
CONTRACTS.update({
 'calendar.source.publish':('command',obj(**SOURCE_CONTENT['properties'],expected_revision=I),SOURCE),
 'calendar.source.read':('query',obj(source_id=ID),obj(source=nullable(SOURCE))),
 'calendar.source.subscribe':('command',obj(source_id=ID,expected_revision=I,expected_subscription_revision=I,subscribe=B),SOURCE),
})
