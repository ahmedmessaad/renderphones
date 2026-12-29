// Runs once a day: reads the official euro rates and saves them through the Specmob API.
// If anything fails, nothing is saved and the site keeps using the last saved day.
const SOURCE = 'https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml'
const ATTEMPTS = 4

export function parseRates(xml) {
  const day = xml.match(/time=['"](\d{4}-\d{2}-\d{2})['"]/)?.[1]
  const per_eur = {}
  for (const [, code, rate] of xml.matchAll(/currency=['"]([A-Z]{3})['"]\s+rate=['"]([\d.]+)['"]/g)) per_eur[code] = Number(rate)
  if (!day || Object.keys(per_eur).length < 15) throw new Error('The rates file has an unexpected format')
  return { day, per_eur }
}

// The API can take a minute to wake up on a free plan.
async function attempt(label, run) {
  for (let i = 1; ; i++) {
    try {
      const res = await run()
      if (res.ok) return res
      const error = new Error(`${label}: HTTP ${res.status} ${(await res.text()).slice(0, 200)}`)
      error.final = res.status >= 400 && res.status < 500 && res.status !== 429
      throw error
    } catch (error) {
      if (error.final || i >= ATTEMPTS) throw error
      await new Promise(resolve => setTimeout(resolve, i * 20_000))
    }
  }
}

export default {
  async scheduled(_event, env) {
    const xml = await (await attempt('rates', () => fetch(SOURCE, { signal: AbortSignal.timeout(30_000) }))).text()
    const saved = await attempt('api', () => fetch(`${env.API_URL}/admin/rates`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Admin-Key': env.ADMIN_API_KEY },
      body: JSON.stringify(parseRates(xml)),
      signal: AbortSignal.timeout(90_000),
    }))
    console.log('saved', await saved.text())
  },
}
