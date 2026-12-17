# LifeWorld runtime capability contract

The World Engine owns the only source for the current
`lifeworld.runtime-capability-catalog` contract in `corpus.json`.

The catalog is data-only. It declares canonical capability identities, the
only provider roles that may participate in formal negotiation, and the exact
provider-role bindings required for each capability. It deliberately contains
no Harbor class, agent implementation, model vendor, endpoint, credential, or
independent contract version.

The order of `capabilities` defines canonical subset order. Every maintained
formal Task Package must explicitly declare only the capabilities its authored
mechanisms require at `agent_runtime.required_capabilities`, with known unique
IDs in catalog order. The compiler fails closed on a missing declaration, an
unknown or duplicate ID, or reordered IDs. Harbor must negotiate the declared
subset before any external runtime resource starts.

Manual interaction is an explicit development profile. It is neither a formal
provider role nor a fallback runtime and therefore does not appear in this
catalog or in formal capability negotiation.

Harbor consumes a byte-for-byte mirror of `corpus.json`; the mirror must never
be edited as an independent source.
