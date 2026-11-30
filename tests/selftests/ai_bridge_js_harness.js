// Offline checks for runtime/midi_remote/kistudio_aibridge.js (run with Node).
//
//   node tests/selftests/ai_bridge_js_harness.js
//
// Pass 1 loads the script against Steinberg's API stub (midiremote_api_v1.js from
//         Cubase's Driver Scripts/.api/v1): every API member the script touches
//         must exist in the installed Cubase API version.
// Pass 2 loads it against a recording mock host and drives the SysEx protocol.
//
// Env: AIBRIDGE_API_STUB overrides the stub path.

'use strict'

const fs = require('fs')
const path = require('path')
const Module = require('module')

const REPO = path.resolve(__dirname, '..', '..')
const SCRIPT = path.join(REPO, 'runtime', 'midi_remote', 'kistudio_aibridge.js')
const TEMPLATE = path.join(REPO, 'runtime', 'ai_bridge', 'script_template.js')
const COMMANDS = JSON.parse(fs.readFileSync(path.join(REPO, 'runtime', 'ai_bridge', 'cubase_commands.json'), 'utf8'))
const STUB = process.env.AIBRIDGE_API_STUB || path.join(
  process.env.USERPROFILE || '', 'Documents', 'Steinberg', 'Cubase', 'MIDI Remote',
  'Driver Scripts', '.api', 'v1', 'midiremote_api_v1.js')

let failures = 0
function check(cond, msg) {
  if (cond) { console.log('  ok   ' + msg) } else { failures++; console.log('  FAIL ' + msg) }
}

function loadScriptWith(api) {
  const origLoad = Module._load
  Module._load = function (request, parent, isMain) {
    if (request === 'midiremote_api_v1') { return api }
    return origLoad.apply(this, arguments)
  }
  try {
    delete require.cache[require.resolve(SCRIPT)]
    require(SCRIPT)
  } finally {
    Module._load = origLoad
  }
}

// ------------------------------------------------------------ ES5 lint --

function lintTemplate() {
  console.log('ES5 lint (template)')
  const src = fs.readFileSync(TEMPLATE, 'utf8')
    .replace(/\/\/.*$/gm, '')
    .replace(/'(?:[^'\\\n]|\\.)*'/g, "''")
  const rules = [[/=>/, 'arrow function'], [/\blet\s/, 'let'], [/\bconst\s/, 'const'],
    [/`/, 'template literal'], [/\bclass\s/, 'class'], [/\.\.\.[a-zA-Z_]/, 'spread']]
  for (const [re, name] of rules) { check(!re.test(src), 'no ' + name) }
}

// ------------------------------------------------------- pass 1: stub --

function passStub() {
  console.log('Pass 1: Steinberg API stub (' + STUB + ')')
  if (!fs.existsSync(STUB)) { check(false, 'stub exists'); return }
  const stub = require(STUB)
  let err = null
  try { loadScriptWith(stub) } catch (e) { err = e }
  check(err === null, 'script loads against the installed API' + (err ? ': ' + err.stack : ''))
}

// ------------------------------------------------------- pass 2: mock --

function makeMockWorld() {
  const world = {
    created: {},        // method name -> [objects returned]
    sent: [],           // SysEx arrays sent by the script
    valueBindings: new Map(),   // cv -> host value
    actionBindings: new Map(),  // cv -> action
    commandBindings: new Map(), // cv -> [category, name]
    hostValues: new Map(),      // host value -> number
    actions: [],        // fired action paths
    commands: [],       // fired [category, name]
    tempo: null,
    times: [],
  }

  function display(hv, v) {
    const p = hv._path
    if (p.endsWith('.mVolume')) { return [v <= 0 ? '-∞' : (40 * Math.log10(v) + 6).toFixed(2), 'dB'] }
    if (p.endsWith('.mPan')) { const x = Math.round((v - 0.5) * 200); return [x === 0 ? 'C' : (x < 0 ? 'L' + (-x) : 'R' + x), ''] }
    return [v >= 0.5 ? 'On' : 'Off', '']
  }

  function hostSet(device, hv, v) {
    world.hostValues.set(hv, v)
    const cv = [...world.valueBindings.entries()].find(([, h]) => h === hv)[0]
    const [d, u] = display(hv, v)
    cv.mOnProcessValueChange(device, v, 0)
    cv.mOnDisplayValueChange(device, d, u)
  }

  const handlers = {
    makeValueBinding(self, [cv, hv]) { world.valueBindings.set(cv, hv); return auto('binding') },
    makeActionBinding(self, [cv, action]) { world.actionBindings.set(cv, action); return auto('abinding') },
    makeCommandBinding(self, [cv, cat, name]) { world.commandBindings.set(cv, [cat, name]); return auto('cbinding') },
    sendMidi(self, [device, bytes]) { world.sent.push(bytes.slice(0)) },
    setProcessValue(self, [device, v]) {
      if (world.valueBindings.has(self)) { hostSet(device, world.valueBindings.get(self), v) }
      if (v > 0 && world.actionBindings.has(self)) { world.actions.push(world.actionBindings.get(self)._path) }
      if (v > 0 && world.commandBindings.has(self)) { world.commands.push(world.commandBindings.get(self)) }
    },
    trigger(self) { world.actions.push(self._path) },
    setTempoBPM(self, [mapping, bpm]) { world.tempo = bpm },
    setTime(self, [mapping, s]) { world.times.push([self._path, s]) },
  }

  let counter = 0
  function auto(p) {
    const store = {}
    let proxy = null
    const fn = function () {}
    proxy = new Proxy(fn, {
      get(t, prop) {
        if (prop === '_path') { return p }
        if (typeof prop === 'symbol') { return undefined }
        if (Object.prototype.hasOwnProperty.call(store, prop)) { return store[prop] }
        const child = auto(p + '.' + String(prop))
        store[prop] = child
        return child
      },
      set(t, prop, value) { store[prop] = value; return true },
      apply(t, thisArg, args) {
        const name = p.slice(p.lastIndexOf('.') + 1)
        if (handlers[name]) {
          const r = handlers[name](thisArg, args)
          if (r !== undefined) { return r }
        }
        const obj = auto(p + '()#' + (counter++))
        ;(world.created[name] = world.created[name] || []).push(obj)
        return obj
      },
    })
    return proxy
  }

  world.api = auto('api')
  return world
}

function sysex(obj) {
  const s = JSON.stringify(obj).replace(/[\u0080-￿]/g, c => '\\u' + c.charCodeAt(0).toString(16).padStart(4, '0'))
  return [0xF0, 0x7D, 0x4B, 0x42, ...Buffer.from(s, 'ascii'), 0xF7]
}

function decode(bytes) {
  return JSON.parse(Buffer.from(bytes.slice(4, -1)).toString('ascii'))
}

function passMock() {
  console.log('Pass 2: mock host')
  const world = makeMockWorld()
  loadScriptWith(world.api)
  const device = { device: true }
  const mapping = { mapping: true }
  const input = world.created.makeMidiInput[0]
  const page = world.created.makePage[0]
  const channels = world.created.makeMixerBankChannel
  check(channels.length === 64 + 4, '68 mixer bank channels (64 + 4 outputs)')
  check(world.commandBindings.size === COMMANDS.count, COMMANDS.count + ' command bindings')

  page.mOnActivate(device, mapping)
  channels[0].mOnTitleChange(device, mapping, 'Bass')
  channels[1].mOnTitleChange(device, mapping, '钢琴 Piano')
  world.sent.length = 0

  const replies = () => world.sent.splice(0).map(decode)
  const send = req => { input.mOnSysex(device, sysex(req)); return replies() }

  let r = send({ op: 'hello', id: 1 })
  check(r[0].t === 'ack' && r[0].ok && r[0].ncmd === COMMANDS.count && r[0].cmd_hash === COMMANDS.hash, 'hello ack carries command table hash')
  check(r[0].mapping === true, 'hello reports active mapping')

  r = send({ op: 'set', id: 2, g: 'ch', i: 0, k: 'vol', v: 0.5 })
  const volHv = [...world.valueBindings.values()].find(h => world.hostValues.get(h) === 0.5)
  check(volHv && volHv._path.endsWith('.mVolume'), 'set moves the bound host volume')
  check(r.some(e => e.t === 'v' && e.g === 'ch' && e.i === 0 && e.k === 'vol' && e.c === 'd' && e.d === '-6.04'), 'display feedback event for ch0 volume')
  check(r[r.length - 1].t === 'ack' && r[r.length - 1].ok, 'set acked')

  r = send({ op: 'dump', id: 3, g: ['ch'] })
  check(r.some(e => e.t === 'title' && e.i === 1 && e.name === '钢琴 Piano'), 'dump returns non-ASCII title intact')
  check(!r.some(e => e.t === 'v' && e.g === 'ch' && e.i === 5), 'dump skips unnamed channels')
  check(r[r.length - 1].t === 'dump_end', 'dump_end terminates dump')

  channels[2].mOnTitleChange(device, mapping, '弦乐')
  const bytes = world.sent.splice(0)[0]
  check(bytes.slice(1, -1).every(b => b < 0x80), 'all SysEx data bytes are 7-bit')

  send({ op: 'act', id: 4, a: 'mix_next' })
  check(world.actions.some(a => a.endsWith('mAction.mNextBank')), 'act fires mixer bank action')
  send({ op: 'act', id: 5, a: 'is_next', n: 3 })
  check(world.actions.filter(a => a.endsWith('mAction.mNext')).length === 3, 'act n=3 fires viewer next three times')
  send({ op: 'act', id: 6, a: 'track_next', via: 'trigger' })
  check(world.actions.some(a => a.endsWith('mAction.mNextTrack')), 'act via trigger')

  r = send({ op: 'cmd', id: 7, i: 0, h: COMMANDS.hash })
  check(r[0].ok && JSON.stringify(world.commands[0]) === JSON.stringify(COMMANDS.commands[0]), 'cmd fires the indexed command')
  r = send({ op: 'cmd', id: 8, i: 0, h: 'stale' })
  check(r[0].ok === false && /mismatch/.test(r[0].err), 'cmd rejects a stale command table')

  send({ op: 'tempo', id: 9, bpm: 128 })
  check(world.tempo === 128, 'tempo sets BPM through the time display')
  send({ op: 'time', id: 10, which: 'pos', s: '5. 1. 1.   0' })
  check(world.times.length === 1 && world.times[0][1] === '5. 1. 1.   0', 'time sets the transport locator')

  r = send({ op: 'meters', id: 11 })
  const chunks = r.filter(e => e.t === 'meters')
  check(chunks.length === 5 && r[r.length - 1].t === 'meters_end', 'meters: 4 channel chunks + 1 output chunk')
  check(r.every(e => JSON.stringify(e).length < 900), 'every message stays below 900 bytes')

  r = send({ op: 'da', id: 20, fn: 'eval', a: [] })
  check(r[0].ok === false && /not allowed/.test(r[0].err), 'direct access rejects calls outside the whitelist')
  r = send({ op: 'datree', id: 21, depth: 1 })
  check(r[0].ok && r[r.length - 1].t === 'rows_end', 'datree answers with rows + rows_end')
  r = send({ op: 'rid', id: 22, ref: 'nothing' })
  check(r[0].ok === false, 'rid rejects unknown host refs')

  r = send({ op: 'nope', id: 12 })
  check(r[0].ok === false && /unknown op/.test(r[0].err), 'unknown op is rejected with an error ack')
  input.mOnSysex(device, [0xF0, 0x7D, 0x4B, 0x42, 0x7B, 0xF7])
  check(decode(world.sent.splice(0)[0]).t === 'err', 'malformed JSON reports err')
  input.mOnSysex(device, [0xF0, 0x41, 0x10, 0xF7])
  check(world.sent.length === 0, 'foreign SysEx is ignored')
}

lintTemplate()
passStub()
passMock()
console.log(failures === 0 ? '\nALL OK' : '\n' + failures + ' FAILURE(S)')
process.exit(failures === 0 ? 0 : 1)
