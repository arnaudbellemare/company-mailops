# Research foundations for Company MailOps

This implementation combines product patterns, open-source systems, internal components, and published research. The sources support design choices; they are not copied implementations.

## Product and open-source patterns

- [Linear Method](https://linear.app/method) and [Linear Triage](https://linear.app/docs/triage) motivate separating intake from accepted work, explicit accept/merge/duplicate/snooze/decline decisions, visible routing, and low-friction ownership.
- [Inbox Zero](https://github.com/elie222/inbox-zero) demonstrates practical AI email rules, drafting, reply tracking, and inbox analytics.
- [Zero](https://github.com/Mail-0/Zero) demonstrates a provider-oriented, privacy-conscious open email client architecture.
- [Letta](https://github.com/letta-ai/letta) motivates explicit agent state and memory rather than pretending each model call has durable company understanding.
- [Wispr Flow](https://wisprflow.ai/) motivates fast cross-application voice input, dictation cleanup, multilingual behavior, personal vocabulary, and reusable snippets. MailOps adopts the interaction pattern, not a dependency.

## Published research

- Bellotti et al., [Agent-assisted task management that reduces email overload](https://doi.org/10.1145/1719970.1719980) motivates extracting implicit tasks and follow-ups from email.
- Kokkalis et al., [EmailValet](https://doi.org/10.1145/2441776.2441922) motivates private, accountable assistance and visible action provenance.
- [EmFore: Online Learning of Email Folder Classification Rules](https://doi.org/10.1145/3583780.3614863) motivates interpretable rules learned from confirmed behavior rather than opaque silent drift.
- Kannan et al., [Smart Reply](https://arxiv.org/abs/1606.04870) establishes the usefulness of response suggestions at scale.
- [I Can't Reply with That](https://doi.org/10.1145/3411764.3445557) motivates conservative drafting, missing-fact disclosure, and protected-action review because plausible suggestions can still be inappropriate.
- [Characterizing and Predicting Enterprise Email Reply Behavior](https://doi.org/10.1145/3077136.3080782) motivates using enterprise relationship and conversation context when predicting response needs.
- [A Design Space for Intelligent and Interactive Writing Assistants](https://doi.org/10.1145/3613904.3642697) motivates keeping user control and evidence visible throughout drafting.
- Raisch and Krakowski, [Artificial Intelligence and Management: The Automation–Augmentation Paradox](https://doi.org/10.5465/amr.2018.0072) supports staged augmentation instead of maximizing full autonomy.
- [A-MEM: Agentic Memory for LLM Agents](https://arxiv.org/abs/2502.12110) motivates linked, evolving memory records instead of a flat ungoverned embedding dump.

## Internal components reused

### Loci

MailOps uses a bounded evidence adapter compatible with Loci's loopback bearer-token API. Company scope must be explicitly configured. Local MailOps case/email evidence is retrieved first; optional Loci `/ask` evidence is appended with a warning because the current endpoint does not return source-level citations. Loci remains the knowledge plane; it does not own tasks or execute email actions.

### Voice Commander, Commander-1, and Clacky

Commander-1 is treated strictly as a dictation-cleanup model. Deterministic MailOps voice intents create revision-bound Voice Commander proposals. Ambiguous reviewed work is handed to Clacky through `clacky.start_task`. Sending maps to Voice Commander's existing critical `email.send` action with two confirmations. MailOps never calls native approval or execution routes.

## Resulting design rules

1. One company, case, role, and time scope for every memory query.
2. One real-world request becomes one case and one primary Beads task.
3. Every recommendation includes evidence, missing facts, confidence, and approval needs.
4. Corrections become explicit learning examples and visible playbook candidates.
5. Playbook autonomy increases only after evaluated historical evidence and human promotion approval.
6. Sending, deletion/moving, payments, prices, legal/financial commitments, and sensitive assignments stay protected regardless of confidence.

