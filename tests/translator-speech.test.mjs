import { readFile } from 'node:fs/promises';
import assert from 'node:assert/strict';
import test from 'node:test';
const source = await readFile(new URL('../app/translator-speech.js', import.meta.url), 'utf8');
const { createTranslatorSpeech, translatorLanguages } = await import(`data:text/javascript;base64,${Buffer.from(source).toString('base64')}`);

function setup(voices = [], timeout = 30) {
  const synth = new EventTarget();
  synth.voices = voices;
  synth.spoken = [];
  synth.getVoices = () => synth.voices;
  synth.speak = u => synth.spoken.push(u);
  synth.resume = () => {};
  synth.cancel = () => {};
  const state = {};
  const controller = createTranslatorSpeech({ synth, createUtterance: text => ({ text }),
    onStatus: v => state.status = v, onError: v => state.error = v,
    onSpeaking: v => state.speaking = v, voiceTimeoutMs: timeout });
  return { synth, state, controller };
}

test('only the three requested languages are offered', () => {
  assert.deepEqual(translatorLanguages, ['English','Hindi','Telugu']);
});

test('waits for delayed Telugu voice and preserves all Unicode text', () => {
  const { synth, state, controller } = setup([{ lang: 'en-IN' }]);
  const text = 'తెలుగు పాఠం చదవండి. '.repeat(40);
  controller.start(text, 'Telugu');
  assert.equal(synth.spoken.length, 0);
  synth.voices.push({ lang: 'te_IN', name: 'Telugu' });
  synth.dispatchEvent(new Event('voiceschanged'));
  for (let i=0; i<synth.spoken.length; i++) {
    const u=synth.spoken[i];
    assert.equal(u.lang, 'te-IN'); assert.equal(u.voice.name,'Telugu');
    u.onstart(); u.onend();
  }
  assert.equal(synth.spoken.map(u=>u.text).join(''),text);
  assert.equal(state.status,'Reading completed.');
  controller.cancel();
});

test('missing Telugu voice reports unavailable and never uses English', async () => {
  const { synth, state, controller }=setup([{lang:'en-US'}],10);
  controller.start('తెలుగు', 'Telugu');
  await new Promise(resolve=>setTimeout(resolve,25));
  assert.equal(synth.spoken.length,0);
  assert.match(state.error,/Telugu speech voice is not available/);
  assert.equal(state.status,''); assert.equal(state.speaking,false);
  controller.cancel();
});

test('silent completion is not reported as successful reading', () => {
  const { synth, state, controller }=setup([{lang:'te-IN'}]);
  controller.start('తెలుగు','Telugu');
  synth.spoken[0].onend();
  assert.match(state.error,/did not start/); assert.equal(state.status,'');
  controller.cancel();
});

test('Stop and language changes prevent stale callbacks from restarting speech', () => {
  const { synth, state, controller }=setup([{lang:'te-IN'},{lang:'hi-IN'}]);
  controller.start('అ'.repeat(200),'Telugu');
  const old=synth.spoken[0]; old.onstart();
  controller.cancel();
  old.onend(); assert.equal(synth.spoken.length,1);
  controller.start('नमस्ते','Hindi');
  old.onerror(); assert.equal(state.error,'');
  const current=synth.spoken[1]; current.onstart(); current.onend();
  assert.equal(state.status,'Reading completed.');
  controller.cancel();
});

test('Stop during voice loading removes the pending request', () => {
  const { synth, controller }=setup();
  controller.start('తెలుగు','Telugu'); controller.cancel();
  synth.voices=[{lang:'te-IN'}]; synth.dispatchEvent(new Event('voiceschanged'));
  assert.equal(synth.spoken.length,0);
});
