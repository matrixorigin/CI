// Run the actual workflow script with a fake Octokit client, without a token.
const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const test = require('node:test')

const workflow = readFileSync(join(__dirname, '../.github/workflows/robot.yaml'), 'utf8')
const job = workflow.match(/^  issue-rm-labels:\n((?:    .*\n|\n)*)/m)[1]
const script = job.split('          script: |\n')[1]
const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor
const run = new AsyncFunction('github', 'context', script)

function assign(login, removeLabel, get) {
  return run({ rest: { issues: { removeLabel, get } } }, {
    repo: { owner: 'example', repo: 'project' },
    payload: { issue: { number: 42 }, assignee: { login } },
  })
}

test('only assignment events use the non-container action', () => {
  assert.match(job, /github.event_name == 'issues' && github.event.action == 'assigned'/)
  assert.match(job, /uses: actions\/github-script@/)
})

test('remove only needs-triage from the assigned issue', async () => {
  const calls = []
  await assign('developer', async args => calls.push(args))
  assert.deepEqual(calls, [
    { owner: 'example', repo: 'project', issue_number: 42, name: 'needs-triage' },
  ])
  await assign('matrix-meow', async () => assert.fail('bot assignment must be ignored'))
})

test('accept a 404 only after confirming the label is absent', async () => {
  const missing = Object.assign(new Error('not found'), { status: 404 })
  const remove = async () => { throw missing }
  let reads = 0
  await assign('developer', remove, async args => {
    reads++
    assert.deepEqual(args, { owner: 'example', repo: 'project', issue_number: 42 })
    return { data: { labels: [{ name: 'bug' }] } }
  })
  assert.equal(reads, 1)
  await assert.rejects(assign('developer', remove, async () => ({
    data: { labels: [{ name: 'needs-triage' }] },
  })), missing)
  const inaccessible = Object.assign(new Error('issue inaccessible'), { status: 404 })
  await assert.rejects(assign('developer', remove, async () => { throw inaccessible }), inaccessible)
})

test('propagate other failures without a follow-up read', async () => {
  for (const status of [403, 500]) {
    const error = Object.assign(new Error('request failed'), { status })
    await assert.rejects(assign('developer', async () => { throw error }), error)
  }
})
