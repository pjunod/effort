'use strict';
// Supported desktop deep links prefill a composer; they do not auto-submit.
window.EffortLaunch = {
  url(provider, prompt, folder = '') {
    if (!['Codex', 'Claude'].includes(provider)) throw new Error('Unsupported agent');
    const params = new URLSearchParams({ [provider === 'Codex' ? 'prompt' : 'q']: prompt });
    if (folder.startsWith('/')) params.set(provider === 'Codex' ? 'path' : 'folder', folder);
    return `${provider === 'Codex' ? 'codex://new' : 'claude://code/new'}?${params}`;
  },
  /** Where an effort can continue, from the server; without it, the two desktop apps. */
  destinations(list) {
    return list?.length ? list : ['Claude', 'Codex'].map(name => ({ id: `${name.toLowerCase()}@desktop`, provider: name.toLowerCase(), place: 'desktop', account: null, name, marked: false }));
  },
  label(d) { return `${d.name} · ${d.place === 'desktop' ? 'Desktop' : 'Terminal'}`; },
  /** The destination a handoff names: its account where that is marked, else its app; Claude's app by default. */
  primary(list, target) {
    const provider = (target?.provider || 'Claude').toLowerCase();
    const named = target?.account ? list.filter(d => d.account === target.account) : [];
    return named.find(d => d.place === 'cli' && d.marked) || named[0]
      || list.find(d => d.provider === provider && d.place === 'desktop') || list[0];
  },
  /** What the dialog says about the account a handoff names. An unmarked desktop app opens whichever account is signed in. */
  targetNote(target, destination) {
    if (!target) return '';
    const who = target.name || target.provider;
    const state = target.state === 'exhausted' ? ' It is out of quota right now; choose another agent or wait.'
      : target.nearly_full ? ' It is close to its usage limit.' : '';
    if (target.account && destination?.account === target.account) return ` The handoff names ${who}: ${this.label(destination)} uses that account.${state}`;
    const sign = target.name ? `make sure the ${target.provider} app is signed in to that account before you press Send` : `continue in ${target.provider}`;
    return ` The handoff names ${who}: ${sign}.${state}`;
  },
  /** One Claude desktop draft that asks the session to start a session for each effort. Each line is data for
   *  that session: an ID, its folder (required) and the short prompt; the efforts' own titles and text are left out. */
  dispatchPrompt(items) {
    const each = items.map(({ id, folder }, i) => `${i + 1}. ${id} in folder ${JSON.stringify(folder)}\n   Prompt: Continue effort ${id}. Read the Effort agent protocol (effort protocol), then start with effort resume ${id} --json and follow its standing instructions. Your first registry write takes the effort over; do not record a handoff yourself.`);
    return `I am asking you to start ${items.length} separate sessions now, one for each effort below, each in its own listed folder as it is (no new worktree), each with exactly the prompt given for it. Do not do any of the efforts' work in this session, and do not run effort commands here.\n\n${each.join('\n')}\n\nIf you cannot start sessions from here, say so and do nothing else. Finish by listing which sessions you started and which you could not.`;
  },
  /** A link back to an agent session that worked on an effort. Codex documents thread links; Claude Code does not. */
  sessionLink(session) {
    if (session?.provider === 'codex' && /^[A-Za-z0-9_-]{8,128}$/.test(session.id || '')) return { url: `codex://threads/${session.id}` };
    if (session?.provider === 'claude' && /^[A-Za-z0-9_-]{8,128}$/.test(session.id || '')) return { command: `claude --resume ${session.id}` };
    return null;
  },
  /** Whether a new session continuing this effort is taking it over from someone else, and why. */
  takeover(doc, provider) {
    const target = provider.toLowerCase();
    const last = (doc.ui?.actor?.agent || '').toLowerCase().replace('gpt', 'codex');
    const reasons = [];
    if (doc.status === 'handoff') reasons.push('it is waiting at a handoff');
    if (doc.ui?.execution?.state === 'running') reasons.push(`a ${doc.ui.execution.provider === 'codex' ? 'Codex' : 'Claude'} session shows recent activity on it`);
    if (last && last !== 'human' && last !== target) reasons.push(`its last registry write came from ${last === 'codex' ? 'Codex' : last === 'claude' ? 'Claude' : last}`);
    if (doc.ui?.stale) reasons.push(`it is stale (no registry write for over ${doc.ui.stale_hours} hours)`);
    return reasons;
  },
  prompt(doc, mode, provider, folder) {
    const protocol = 'Read the Effort agent protocol (effort protocol). Use effort, with revision checks and unique operation IDs for updates.';
    const standing = mode === 'start'
      ? 'Run effort instructions first and follow the standing instructions, paths and credential references it prints for the whole session.'
      : 'The resume output ends with my standing instructions, paths and credential references; follow them for the whole session. Give secrets to programs only through effort secret run (environment) or stdin, never as command-line arguments, and never print them.';
    if (mode === 'start') return `${protocol}\n${standing}\nCheck for an existing matching effort before creating one. Preserve my request and acceptance criteria, and maintain checkpoints yourself.\n\nWhat I want to build:\n`;
    const resume = `Continue effort ${doc.id} in ${provider}. Start with effort resume ${doc.id} --json. Read the live record, origin objective and source chain (including gaps), registry intake request, criteria, decisions, checkpoint, evidence, blockers, processes, and exact next action. Preserve the original programme; finishing this slice does not establish completion of sibling work or the original goal. The UI observed revision ${doc.revision}; use the current revision, not this historical value.`;
    const workspace = folder ? `The selected workspace is ${JSON.stringify(folder)}. Verify it is the intended live workspace; preserve dirty, untracked and ignored files. Follow its storage and isolation instructions.` : 'Resolve the intended workspace from the registry and verify it exists before implementation. Do not invent or silently substitute a workspace.';
    const ownership = 'The UI has not captured uncheckpointed conversation state, stopped another agent, or transferred an active workspace. Check current ownership and live processes before editing; coordinate or use an isolated workspace if another session is active. Preserve process dispositions and unresolved checks. Do not restart work already running.';
    const reasons = this.takeover(doc, provider);
    const action = reasons.length
      ? `You are taking this effort over because ${reasons.join('; ')}. Reconcile the recorded checkpoint and any preserved handoff with the live workspace before editing, and account for processes the previous owner left. Do not record a handoff yourself: your first registry write (binding your workspace, or a checkpoint) marks the effort Active and records this session as the new owner. Do not claim an earlier agent stopped or that unrecorded context was recovered. Then continue the next action and checkpoint after meaningful progress.`
      : 'Continue the next action and maintain checkpoints yourself after meaningful progress. Preserve agreed scope and acceptance criteria.';
    return `${protocol}\n\n${resume}\n\n${standing}\n\n${workspace}\n\n${ownership}\n\n${action}\n\nIf the effort is complete, review and report its state; do not reopen or add scope without an explicit new request.`;
  }
};
