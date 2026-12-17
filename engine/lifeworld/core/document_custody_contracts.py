"""Paper originals and produced copies, separate from digital file ownership."""
from ..authoring.schema import object_schema, array_schema, nullable
S={'type':'string'}
ID={'type':'string','minLength':1,'maxLength':200}
I={'type':'integer'}
B={'type':'boolean'}
def obj(**fields):return object_schema(fields,list(fields))
HISTORY=obj(from_ref=S,to_ref=ID,at=ID,place_id=ID,reason=S)
OFFER=obj(recipient_ref=S,expires_at=S,reason=S)
PHYSICAL=obj(physical_id=ID,document_id=ID,document_version=I,name=ID,
    kind={'type':'string','enum':['original','printed_copy','photo_print']},quantity={'type':'integer','minimum':1,'maximum':1000},
    producer_ref=ID,owner_ref=ID,holder_ref=ID,created_at=ID,revision=I,offer=OFFER,history=array_schema(HISTORY))
PUBLIC=obj(**PHYSICAL['properties'],document_valid=B,document_current=B)
EDIT=dict(physical_id=ID,expected_revision=I)
CONTRACTS={
 'document.physical.register':('command',obj(physical_id=ID,document_id=ID,document_version=I,name=ID,kind=PHYSICAL['properties']['kind'],quantity=PHYSICAL['properties']['quantity']),PUBLIC),
 'document.physical.read':('query',obj(physical_id=ID),obj(physical=nullable(PUBLIC))),
 'document.physical.list':('query',obj(offset={'type':'integer','minimum':0}),obj(physical=array_schema(PUBLIC,maximum=25),next_offset=I)),
 'document.custody.offer':('command',obj(**EDIT,recipient_ref=ID,expires_at=ID,reason=ID),PUBLIC),
 'document.custody.cancel':('command',obj(**EDIT),PUBLIC),
 'document.custody.accept':('command',obj(**EDIT),PUBLIC),
}
