// The official SDK host returns only after its complete Cordis tree is ready.
// Keep its EOF/signal/shutdown lifecycle and bare-module resolution unchanged.
await import('file:///opt/desktop-helpers/agents/dsh/node_modules/@deepseek-ai/dsh-sdk-jsonrpc-demo/lib/packaged-bin.js');
process.stdout.write(JSON.stringify({ method: 'runtime/ready', params: { harness: 'dsh' } }) + '\n');
