// Trace every call of an OpenAI-compatible client. Needs OPENAI_API_KEY (or use Groq, see below).
//   npm install openai
import OpenAI from 'openai'
import TraceMind from 'tracemind-sdk'

const tm = new TraceMind()
const openai = tm.wrapOpenAI(new OpenAI())       // same API as before, now traced

const res = await openai.chat.completions.create({
  model: 'gpt-4o-mini',
  messages: [{ role: 'user', content: 'What is the capital of France?' }],
})
console.log(res.choices[0].message.content)

// Groq (or any OpenAI-compatible endpoint): tell TraceMind the provider so costs use the right prices.
//   const groq = tm.wrapOpenAI(new OpenAI({ baseURL: 'https://api.groq.com/openai/v1', apiKey: process.env.GROQ_API_KEY }), { provider: 'groq' })
// Streaming works too; add stream_options: { include_usage: true } to get token counts.

await tm.shutdown()
