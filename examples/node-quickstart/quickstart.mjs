// Runs with no LLM key: a fake "support bot" stands in for your real app.
//
//   export TRACEMIND_API_KEY=ef_live_...            (from `python -m backend.demo` or POST /api/projects)
//   export TRACEMIND_BASE_URL=http://localhost:8000  (the default)
//   node quickstart.mjs
import TraceMind from 'tracemind-sdk'

const tm = new TraceMind()                       // reads TRACEMIND_API_KEY / TRACEMIND_BASE_URL

// 1. Wrap any async function. Its argument becomes the trace input, its result the output.
const answer = tm.trace('support_bot', async (question) => {
  await new Promise(r => setTimeout(r, 50))      // pretend to call a model
  return question.includes('refund')
    ? 'Sorry, I cannot help with that.'          // a bad answer, so the judge has something to catch
    : 'Our store is open 9am to 6pm, Monday to Saturday.'
})

for (const q of ['What are your opening hours?', 'How do I get a refund?', 'Do you ship abroad?']) {
  console.log(`${q}\n  -> ${await answer(q)}`)
}

// 2. Or log a result you already have. Pass `score` (0-10) if you computed one yourself.
tm.log({ name: 'support_bot', input: 'Is the shop open on Sunday?', output: 'No, we are closed on Sundays.' })

await tm.shutdown()                              // sends anything still buffered
console.log(`\nDone. Open the dashboard -> Traces. The judge scores them within about a minute.`)
