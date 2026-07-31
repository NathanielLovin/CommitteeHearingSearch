import { useState, useEffect, useMemo } from 'react'

// A hit is a chunk of a hearing, not a whole hearing. That is the design
// premise: the searchable unit is "who said what, when", so every result
// carries a speaker, a committee, a date, and a timestamp that deep-links into
// the video at the moment the words were spoken.
//
// Field names come straight from chunk_captions.py's chunk records, so the same
// component renders the demo index and the real ColBERT results without a
// translation layer:
//
//   speaker_name / speaker / labels[]   who is talking (fullest form first)
//   speaker_role                        chair | ranking_member | member | witness | ...
//   speaker_confidence                  worst per-turn diarization confidence in the chunk
//   start_seconds / end_seconds         float seconds; `start` is the HH:MM:SS.mmm string
//   title / committee / chamber / date  hearing identity
//   meeting_url                         the committee's event page
//   video_id                            NOT produced by the chunker — joined in by
//                                       build_demo_index.py, and required in the
//                                       index for deep links to work
//
// Anything read off a result is accessed defensively: the Senate caption path
// has no roster, so `speaker_name`, `speaker_role`, and `speaker_confidence`
// are null there while `speaker` is still populated.

// modal_search.py serves the ColBERT index with CORS wide open, so the browser
// calls it directly and the Flask proxy is only needed if you'd rather not ship
// the URL to the client. Override with VITE_SEARCH_URL, or set it to `/search`
// to route through the proxy.
const SEARCH_URL =
  import.meta.env.VITE_SEARCH_URL ||
  'https://nathaniellovin--committee-search-flask-app.modal.run/search'
const FACETS_URL = SEARCH_URL.replace(/\/search$/, '/committees')

// MAX_K in modal_search.py. Asking for more is silently clamped, so the UI
// stops offering "load more" at the ceiling instead of re-requesting the same
// hundred hits forever.
const MAX_K = 100
const PAGE = 10

const CHAMBERS = ['All', 'House', 'Senate']
const ROLES = ['All', 'member', 'chair', 'ranking_member', 'witness', 'staff', 'other']

const ROLE_LABELS = {
  All: 'Any role',
  member: 'Member (any)',
  chair: 'Chair only',
  ranking_member: 'Ranking member only',
  witness: 'Witness',
  staff: 'Staff',
  other: 'Other',
}

// The roster assigns a chair and a ranking member their leadership role instead
// of `member`, but they *are* members — filtering to "member" and losing the two
// people who speak most is a wrong answer. So `member` matches the whole class,
// and the narrower options stay available for when you want only the gavel.
const ROLE_GROUPS = {
  member: ['member', 'chair', 'ranking_member'],
}

function matchesRole(result, role) {
  if (role === 'All') return true
  const group = ROLE_GROUPS[role]
  return group ? group.includes(result.speaker_role) : result.speaker_role === role
}

// Deep link straight to the spoken moment. YouTube honours `&t=<seconds>s`,
// which is what makes a hearing transcript useful rather than merely readable.
// Senate hearings live on ISVP, which has no documented timestamp parameter, so
// those fall back to the hearing page and the UI shows the timestamp instead of
// promising a jump it can't deliver.
function videoLink(result) {
  // The index builds `video_url` already; only construct one when serving the
  // local demo bundle, which has `video_id` but no assembled link.
  if (result.video_url) return result.video_url
  if (result.video_id) {
    const at = Math.max(0, Math.floor(result.start_seconds || 0))
    return `https://www.youtube.com/watch?v=${result.video_id}&t=${at}s`
  }
  return result.meeting_url || null
}

// The fullest available form of the speaker's name. The roster gives a real name
// ("Tom Schultz") on the WhisperX path; Senate captions only reach a surname;
// and a chunk whose speaker never got attributed falls back to its raw label.
function speakerOf(result) {
  return (
    result.speaker_name ||
    result.speaker ||
    (result.labels && result.labels[0]) ||
    null
  )
}

function timestamp(seconds) {
  if (seconds == null) return '--:--'
  const total = Math.floor(seconds)
  const h = Math.floor(total / 3600)
  const m = Math.floor((total % 3600) / 60)
  const s = total % 60
  const mm = String(m).padStart(2, '0')
  const ss = String(s).padStart(2, '0')
  return h > 0 ? `${h}:${mm}:${ss}` : `${mm}:${ss}`
}

// `allLabel` names the dimension on the unfiltered option, so a row of
// dropdowns reads "All chambers / All committees / Any role / All speakers"
// instead of four identical "All"s that give no clue what they filter. The
// option's *value* stays "All", so the filter logic is untouched.
function Dropdown({ options, selected, setter, labels, allLabel }) {
  const display = (value) => {
    if (value === 'All' && allLabel) return allLabel
    return (labels && labels[value]) || value
  }
  return (
    <select
      className="mx-1 my-1 bg-gray-50 border border-gray-300 text-gray-900 text-sm rounded-lg focus:ring-blue-500 focus:border-blue-500 px-4 py-2.5 dark:bg-gray-700 dark:border-gray-600 dark:text-white"
      value={selected}
      onChange={(e) => setter(e.target.value)}
      aria-label={allLabel || 'Filter'}
    >
      {options.map((value, i) => (
        <option key={i} value={value}>
          {display(value)}
        </option>
      ))}
    </select>
  )
}

function Result({ result, index }) {
  const link = videoLink(result)
  const speaker = speakerOf(result)
  // Low-confidence attributions are shown, not hidden, but marked. The chunker
  // carries the *worst* per-turn confidence in the chunk, so this flags a chunk
  // where any part of the attribution was shaky. Presenting a guess as fact is
  // the failure mode worth designing against here.
  const shaky =
    result.speaker_confidence && result.speaker_confidence !== 'high'
  // A chunk that spans a speaker change is labelled by its dominant speaker;
  // saying so is more honest than implying one person said all of it.
  const others = (result.speakers || []).filter(
    (s) => s && s !== result.speaker && s !== 'UNATTRIBUTED',
  ).length

  return (
    <div className="py-4">
      <div className="flex flex-wrap items-baseline gap-x-2">
        <span className="text-xs text-gray-500 dark:text-gray-400">{index}.</span>
        <h3 className="text-base font-bold text-gray-900 dark:text-gray-100">
          {speaker || 'Unattributed'}
        </h3>
        {result.speaker_role && (
          <span className="rounded-full bg-neutral-200 dark:bg-neutral-700 px-2 py-0.5 text-xs">
            {ROLE_LABELS[result.speaker_role] || result.speaker_role}
          </span>
        )}
        {shaky && (
          <span
            className="rounded-full bg-amber-100 dark:bg-amber-900 px-2 py-0.5 text-xs"
            title="At least one turn in this passage was attributed with less than high confidence"
          >
            {result.speaker_confidence} confidence
          </span>
        )}
        {others > 0 && (
          <span
            className="text-xs text-gray-500 dark:text-gray-400"
            title={(result.speakers || []).join(', ')}
          >
            + {others} other {others === 1 ? 'speaker' : 'speakers'}
          </span>
        )}
      </div>

      <p className="text-sm text-gray-600 dark:text-gray-400">
        {result.committee}
        {result.date ? ` · ${result.date}` : ''}
        {result.title ? ` · ${result.title}` : ''}
      </p>

      <p className="my-2 text-sm text-gray-800 dark:text-gray-200">{result.text}</p>

      <p className="flex flex-wrap items-center gap-3 text-sm">
        {link ? (
          <a
            className="rounded-full bg-neutral-400 hover:bg-neutral-200 dark:bg-neutral-600 dark:hover:bg-neutral-700 px-4 py-2 font-medium text-blue-700 dark:text-blue-300"
            href={link}
            target="_blank"
            rel="noreferrer"
          >
            {result.video_id
              ? `Watch at ${timestamp(result.start_seconds)}`
              : 'Hearing page'}
          </a>
        ) : (
          <span className="text-gray-500">at {timestamp(result.start_seconds)}</span>
        )}
        {result.meeting_url && result.video_id && (
          <a
            className="font-medium text-blue-600 underline dark:text-blue-500 hover:no-underline"
            href={result.meeting_url}
            target="_blank"
            rel="noreferrer"
          >
            Committee page
          </a>
        )}
      </p>
    </div>
  )
}

// --- Local demo index -----------------------------------------------------
// The semantic index isn't built yet, so the app ships usable without it: if
// /search is unreachable it loads hearing_turns.json and ranks locally by term
// overlap. That is keyword matching, not semantic search — it exists so the UI
// is demoable against real transcripts today, and the banner says so rather
// than letting anyone mistake it for the real ranker.
function localSearch(chunks, query, k) {
  const terms = query.toLowerCase().match(/[a-z0-9']+/g) || []
  if (!terms.length) return []
  const scored = []
  for (const chunk of chunks) {
    const haystack = `${chunk.text} ${speakerOf(chunk) || ''} ${chunk.title || ''}`.toLowerCase()
    let score = 0
    for (const term of terms) {
      // Count occurrences, with a small bonus for longer (more specific) terms.
      const hits = haystack.split(term).length - 1
      if (hits) score += hits * (1 + term.length / 10)
    }
    if (score > 0) scored.push({ ...chunk, score })
  }
  scored.sort((a, b) => b.score - a.score)
  return scored.slice(0, k)
}

function App() {
  const [query, setQuery] = useState('')
  const [results, setResults] = useState([])
  const [displayLength, setDisplayLength] = useState(PAGE)
  const [loading, setLoading] = useState(false)
  const [searched, setSearched] = useState(false)
  const [demoIndex, setDemoIndex] = useState(null)
  const [usingDemo, setUsingDemo] = useState(false)
  const [mayHaveMore, setMayHaveMore] = useState(false)
  const [fetchedK, setFetchedK] = useState(0)
  const [facets, setFacets] = useState([])

  const [chamber, setChamber] = useState('All')
  const [committee, setCommittee] = useState('All')
  const [role, setRole] = useState('All')
  const [speaker, setSpeaker] = useState('All')

  // The index publishes its own facets, which is a better committee list than
  // whatever happened to land in the last 100 hits — it lets you narrow to a
  // committee that the current result set missed entirely. Falls back to the
  // result set when /committees is unavailable (demo mode, or no facets file).
  useEffect(() => {
    fetch(FACETS_URL)
      .then((resp) => (resp.ok ? resp.json() : []))
      .then((rows) => setFacets(Array.isArray(rows) ? rows : []))
      .catch(() => setFacets([]))
  }, [])

  const committees = useMemo(() => {
    const fromFacets = facets
      .filter((f) => chamber === 'All' || f.chamber === chamber.toLowerCase())
      .map((f) => f.committee)
    const names = fromFacets.length
      ? fromFacets
      : results.map((r) => r.committee)
    return ['All', ...new Set(names.filter(Boolean))].sort()
  }, [facets, results, chamber])
  const speakers = useMemo(
    () => ['All', ...new Set(results.map(speakerOf).filter(Boolean))].sort(),
    [results],
  )

  const filtered = useMemo(
    () =>
      results.filter(
        (r) =>
          (chamber === 'All' || r.chamber === chamber.toLowerCase()) &&
          (committee === 'All' || r.committee === committee) &&
          matchesRole(r, role) &&
          (speaker === 'All' || speakerOf(r) === speaker),
      ),
    [results, chamber, committee, role, speaker],
  )

  useEffect(() => setDisplayLength(PAGE), [chamber, committee, role, speaker])

  // A chamber or committee change is a *new query* against the index, not a
  // filter over the hits already in hand — otherwise narrowing to a committee
  // leaves you with whatever few of the 100 global hits happened to be from it.
  // Role and speaker stay local, so those stay instant.
  useEffect(() => {
    if (!searched || usingDemo || loading || !query.trim()) return
    runSearch(Math.max(fetchedK, PAGE * 3), { keepFilters: true })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [chamber, committee])

  const canFetchMore = !usingDemo && mayHaveMore && fetchedK < MAX_K

  const resetFilters = () => {
    setChamber('All')
    setCommittee('All')
    setRole('All')
    setSpeaker('All')
    setDisplayLength(PAGE)
  }

  // Chamber and committee are pushed to the index; role and speaker are applied
  // client-side. That split is the API's, not a preference: modal_search.py
  // filters on committee/chamber/caption_name/speaker/date but has no notion of
  // a speaker's role, and its `speaker` filter matches the bare surname rather
  // than the roster's full name. Narrowing server-side matters because ColBERT
  // applies k before metadata filtering, so an unfiltered query can spend all
  // 100 slots on one committee.
  const runSearch = async (k, { keepFilters = false } = {}) => {
    if (!query.trim()) return
    setLoading(true)
    if (!keepFilters) resetFilters()
    setSearched(true)

    const body = { query, k }
    if (chamber !== 'All') body.chamber = chamber.toLowerCase()
    if (keepFilters && committee !== 'All') body.committee = committee

    try {
      const resp = await fetch(SEARCH_URL, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      })
      if (!resp.ok) throw new Error(`search returned ${resp.status}`)
      const data = await resp.json()
      // The API wraps hits: {query, k, filters, n_results, may_have_more, results}
      setResults(data.results || [])
      setMayHaveMore(Boolean(data.may_have_more))
      setFetchedK(k)
      setUsingDemo(false)
    } catch {
      // Index unreachable — fall back to the transcripts bundled with the build.
      let chunks = demoIndex
      if (!chunks) {
        try {
          const resp = await fetch('/hearing_turns.json')
          chunks = await resp.json()
          setDemoIndex(chunks)
        } catch {
          chunks = []
          setDemoIndex([])
        }
      }
      setResults(localSearch(chunks, query, k))
      setMayHaveMore(false)
      setFetchedK(k)
      setUsingDemo(true)
    }
    setLoading(false)
  }

  const search = () => runSearch(PAGE * 3)

  // Two different "more" actions share one button: reveal more of what we have,
  // or go back to the index for a bigger k when the local list is exhausted.
  const loadMore = () => {
    if (displayLength < filtered.length) {
      setDisplayLength(displayLength + PAGE)
    } else if (canFetchMore) {
      runSearch(Math.min(fetchedK + PAGE * 3, MAX_K), { keepFilters: true })
    }
  }

  return (
    <div className="m-auto w-11/12 max-w-4xl pt-8 pb-16">
      <h1 className="text-center text-3xl font-bold text-gray-900 dark:text-gray-100">
        Committee Hearing Search
      </h1>
      <p className="mt-2 text-center text-sm text-gray-600 dark:text-gray-400">
        Search what was actually said in congressional hearings — by topic, by
        speaker, by committee.
      </p>
      <p className="text-center text-sm text-gray-600 dark:text-gray-400">
        Every result jumps to the moment in the video where the words were spoken.
      </p>

      <p className="mt-4 text-center">
        <textarea
          className="w-full max-w-2xl p-4 text-sm bg-gray-50 rounded-lg border border-gray-300 focus:ring-blue-500 focus:border-blue-500 dark:bg-gray-700 dark:border-gray-600 dark:text-white"
          rows="3"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          onKeyDown={(e) => {
            // Enter searches; Shift+Enter adds a newline.
            if (e.key === 'Enter' && !e.shiftKey) {
              e.preventDefault()
              search()
            }
          }}
          placeholder='Search for a topic, for example "spectrum auction authority" or "who testified about broadband permitting"'
        />
      </p>

      <p className="text-center">
        <button
          className="text-white bg-neutral-500 hover:bg-neutral-400 focus:outline-none focus:ring-4 focus:ring-blue-300 font-medium rounded-full text-sm px-6 py-2.5 my-2 dark:bg-neutral-600 dark:hover:bg-neutral-700"
          onClick={search}
        >
          Search
        </button>
      </p>

      {usingDemo && results.length > 0 && (
        <p className="mx-auto max-w-2xl rounded-lg bg-amber-100 dark:bg-amber-900 p-3 text-center text-sm">
          Demo index: keyword matching over the transcripts bundled with this
          build, not the semantic index. Ranking will change once the search
          backend is connected.
        </p>
      )}

      {results.length > 0 && (
        <p className="mt-3 text-center">
          <Dropdown
            options={CHAMBERS}
            selected={chamber}
            setter={setChamber}
            allLabel="All chambers"
          />
          <Dropdown
            options={committees}
            selected={committee}
            setter={setCommittee}
            allLabel="All committees"
          />
          <Dropdown
            options={ROLES}
            selected={role}
            setter={setRole}
            labels={ROLE_LABELS}
            allLabel="Any role"
          />
          <Dropdown
            options={speakers}
            selected={speaker}
            setter={setSpeaker}
            allLabel="All speakers"
          />
        </p>
      )}

      {loading && (
        <div role="status" className="flex justify-center py-6">
          <svg
            aria-hidden="true"
            className="w-8 h-8 animate-spin text-gray-200 dark:text-gray-600 fill-blue-600"
            viewBox="0 0 100 101"
            fill="none"
            xmlns="http://www.w3.org/2000/svg"
          >
            <path
              d="M100 50.5908C100 78.2051 77.6142 100.591 50 100.591C22.3858 100.591 0 78.2051 0 50.5908C0 22.9766 22.3858 0.59082 50 0.59082C77.6142 0.59082 100 22.9766 100 50.5908ZM9.08144 50.5908C9.08144 73.1895 27.4013 91.5094 50 91.5094C72.5987 91.5094 90.9186 73.1895 90.9186 50.5908C90.9186 27.9921 72.5987 9.67226 50 9.67226C27.4013 9.67226 9.08144 27.9921 9.08144 50.5908Z"
              fill="currentColor"
            />
            <path
              d="M93.9676 39.0409C96.393 38.4038 97.8624 35.9116 97.0079 33.5539C95.2932 28.8227 92.871 24.3692 89.8167 20.348C85.8452 15.1192 80.8826 10.7238 75.2124 7.41289C69.5422 4.10194 63.2754 1.94025 56.7698 1.05124C51.7666 0.367541 46.6976 0.446843 41.7345 1.27873C39.2613 1.69328 37.813 4.19778 38.4501 6.62326C39.0873 9.04874 41.5694 10.4717 44.0505 10.1071C47.8511 9.54855 51.7191 9.52689 55.5402 10.0491C60.8642 10.7766 65.9928 12.5457 70.6331 15.2552C75.2735 17.9648 79.3347 21.5619 82.5849 25.841C84.9175 28.9121 86.7997 32.2913 88.1811 35.8758C89.083 38.2158 91.5421 39.6781 93.9676 39.0409Z"
              fill="currentFill"
            />
          </svg>
          <span className="sr-only">Loading...</span>
        </div>
      )}

      {!loading && searched && filtered.length === 0 && (
        <p className="py-8 text-center text-sm text-gray-600 dark:text-gray-400">
          {results.length === 0
            ? 'No matches.'
            : 'No results match these filters.'}
        </p>
      )}

      {filtered.length > 0 && (
        <>
          <p className="mt-4 text-sm text-gray-600 dark:text-gray-400">
            {filtered.length} matching turn{filtered.length === 1 ? '' : 's'}
            {filtered.length !== results.length && ` of ${results.length} retrieved`}
          </p>
          <div className="divide-y-2 divide-slate-300 dark:divide-slate-700">
            {filtered.slice(0, displayLength).map((result, i) => (
              <Result key={i} result={result} index={i + 1} />
            ))}
          </div>
        </>
      )}

      {(displayLength < filtered.length || canFetchMore) && (
        <p className="text-center">
          <button
            className="text-white bg-neutral-500 hover:bg-neutral-400 font-medium rounded-full text-sm px-6 py-2.5 my-4 dark:bg-neutral-600 dark:hover:bg-neutral-700"
            onClick={loadMore}
            disabled={loading}
          >
            Load More
          </button>
        </p>
      )}

      {searched && !loading && filtered.length > 0 && !canFetchMore && (
        <p className="pb-4 text-center text-xs text-gray-500 dark:text-gray-400">
          {fetchedK >= MAX_K && mayHaveMore
            ? `Showing the top ${MAX_K} passages, the most the index returns for one query. Narrow by committee or chamber to reach further down.`
            : 'End of results.'}
        </p>
      )}
    </div>
  )
}

export default App
