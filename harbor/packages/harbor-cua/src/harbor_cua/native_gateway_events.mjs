// Private observation of original Gateway broadcasts. No Agent or business writes.
export class NativeGatewayEventJournal {
  constructor(sessionId, {maxFrames = 4096, maxBytes = 32 * 1024 * 1024, pageChars = 1024 * 1024} = {}) {
    this.sessionId = sessionId; this.maxFrames = maxFrames; this.maxBytes = maxBytes;
    if (!Number.isSafeInteger(pageChars) || pageChars < 1 || pageChars > 1024 * 1024) throw new Error('invalid native event page capacity');
    this.pageChars = pageChars; this.frames = new Map(); this.bytes = 0; this.highest = 0; this.acknowledged = 0; this.failure = null;
  }
  capture(raw) {
    try {
      const frame = JSON.parse(raw), seq = frame.seq;
      if (frame.type !== 'event' || !Number.isSafeInteger(seq) || seq < 1) return;
      if (seq <= this.highest) throw new Error('native Gateway broadcast sequence repeated');
      this.highest = seq;
      if (this.failure) return;
      const bytes = Buffer.byteLength(raw);
      if (this.frames.size >= this.maxFrames || this.bytes + bytes > this.maxBytes) {
        throw new Error('native Gateway event retention capacity exceeded');
      }
      this.frames.set(seq, raw); this.bytes += bytes;
    } catch (error) { this.failure ??= error; }
  }
  query({sessionKey, afterSeq, throughSeq, ackSeq, offset = 0}) {
    if (!this.sessionId || sessionKey !== this.sessionId) throw new Error('native event query outside owned session');
    if (this.failure) throw this.failure;
    for (const value of [afterSeq, throughSeq, ackSeq, offset]) {
      if (!Number.isSafeInteger(value) || value < 0) throw new Error('invalid native event sequence');
    }
    if (afterSeq > throughSeq || throughSeq > this.highest || ackSeq > afterSeq ||
        ackSeq < this.acknowledged || throughSeq - afterSeq > this.maxFrames) {
      throw new Error('native event range is unavailable');
    }
    if (afterSeq === throughSeq && offset !== 0) throw new Error('invalid empty native event page');
    // Page original strings, including a single large native frame. Even the
    // worst JSON escaping remains well below the pinned client's 25 MiB limit.
    const fragments = []; let remaining = this.pageChars;
    for (let seq = afterSeq + 1; seq <= throughSeq && remaining > 0; seq++) {
      if (!this.frames.has(seq)) throw new Error('native event range has a missing original frame');
      const raw = this.frames.get(seq), start = seq === afterSeq + 1 ? offset : 0;
      if (start >= raw.length) throw new Error('invalid native event fragment offset');
      const data = raw.slice(start, start + remaining);
      fragments.push({seq, offset: start, total: raw.length, raw: data});
      remaining -= data.length;
      if (start + data.length < raw.length) break;
    }
    for (const [seq, raw] of this.frames) {
      if (seq > ackSeq) break;
      this.frames.delete(seq); this.bytes -= Buffer.byteLength(raw);
    }
    this.acknowledged = ackSeq;
    return {fragments};
  }
}

export class NativeGatewayEventStream {
  constructor({read, dispatch, audit = () => {}, acknowledgeEvery = 128}) {
    this.read = read; this.dispatch = dispatch; this.audit = audit;
    this.acknowledgeEvery = acknowledgeEvery; this.last = null; this.acknowledged = 0;
    this.chain = Promise.resolve();
  }
  accept(frame) {
    const work = this.chain.then(() => this.consume(frame));
    this.chain = work;
    return work;
  }
  async consume(frame) {
    const seq = frame.seq;
    if (seq === undefined) { this.dispatch(frame); return; }
    if (!Number.isSafeInteger(seq) || seq < 1 || (this.last !== null && seq <= this.last)) {
      throw new Error('native Gateway event sequence is invalid or repeated');
    }
    if (this.last !== null && seq > this.last + 1) {
      const after = this.last, through = seq - 1;
      const recovered = []; let cursor = after, offset = 0, pending = '', total = null, pages = 0;
      while (cursor < through) {
        const result = await this.read({afterSeq: cursor, throughSeq: through, ackSeq: after, offset});
        if (!Array.isArray(result.fragments) || result.fragments.length === 0) {
          throw new Error('native Gateway event recovery omitted original frames');
        }
        pages++;
        for (const part of result.fragments) {
          if (part.seq !== cursor + 1 || part.seq > through || part.offset !== offset ||
              typeof part.raw !== 'string' || !part.raw.length || !Number.isSafeInteger(part.total) ||
              part.total < 1 || part.total > 32 * 1024 * 1024 || (total !== null && total !== part.total) ||
              offset + part.raw.length > part.total) {
            throw new Error('native event recovery changed fragment or frame identity');
          }
          total = part.total; pending += part.raw; offset += part.raw.length;
          if (offset === total) {
            const value = JSON.parse(pending);
            if (value.type !== 'event' || value.seq !== cursor + 1 || typeof value.event !== 'string') {
              throw new Error('native event recovery changed sequence or frame identity');
            }
            recovered.push(value); cursor++; offset = 0; pending = ''; total = null;
          }
        }
      }
      // Validate the complete range before delivering any replayed facts.
      for (const original of recovered) this.dispatch(original);
      this.acknowledged = after;
      this.audit({phase: 'event_gap_recovered', expected: after + 1, received: seq,
        recovered_frames: recovered.length, query_pages: pages, source: 'native_gateway_original_broadcasts'});
    }
    this.dispatch(frame); this.last = seq;
    if (seq - this.acknowledged >= this.acknowledgeEvery) {
      const result = await this.read({afterSeq: seq, throughSeq: seq, ackSeq: seq});
      if (!Array.isArray(result.fragments) || result.fragments.length !== 0) throw new Error('invalid native event acknowledgement');
      this.acknowledged = seq;
    }
  }
}
