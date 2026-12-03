# Background memory review

Open `/memory` in the iCode TUI. **Manual review** is the default. Select **Review now** to review saved iCode chats and approved knowledge once with the current model. Close the panel and continue your task while it runs. Reopen it to see progress and suggestions. Exiting the application preserves completed batches.

Choose **Weekly review** for automatic consolidation. The first due pass can start when idle. Later automatic passes start at least seven days after the last start, across all windows sharing the library. Each automatic pass sends at most eight batches, prioritizing repairs and new evidence related to earlier experience. A manual pass is bounded as well: it sends at most 64 batches and keeps its place, so reviewing a large backlog takes several runs instead of one unbounded billable sweep. A manual pass can resume early and starts a new seven-day interval. Switch to **Manual review** to stop scheduled runs. Turning all memory off stops background review.

## Reviewing suggestions

Dreaming looks for durable preferences, decisions with reasons, actionable lessons and unfinished intentions. Every new suggestion quotes at least one of your own messages as evidence; tool results and assistant text only corroborate it, so agent-reported work alone never becomes a memory. Sessions from one-off scratch directories (replay arms, experiment runs, fixtures, container workspaces, platform temp folders) are not reviewed. Suggestions appear in **Review**. Expand the source to check the excerpt, its role and the chat or knowledge reference. Accept, edit or discard each suggestion. Accepted memories become eligible for use in future tasks.

The scan reads saved main chat text, original messages retained in folds, paired textual tool results, approved memories and their knowledge pages. Long texts are processed in pieces. A relevant original excerpt from another chat in the same workspace can corroborate an experience. Only iCode sources are read. Excluded messages, system instructions, model reasoning, binary attachments and echoed memory tool results are skipped. Deleted source material cannot be recovered. A reviewed batch can produce zero suggestions.

Two independent chats, two approved memories, or a new case and an independent approved memory can support a Markdown method with steps and an observable check. Its page cites the source memory versions or the chat and message identifiers. A chat and a note drawn from it count as one observation. A new case can also propose a correction to a specific approved version. Review suggestions before adopting them.

When a note cites a chat, message identifier and quote, the worker checks that original occurrence first. A newly added note can therefore be checked against a previously reviewed chat. A personal note referring to a project chat reopens only the user's original cited words across that boundary.

For example, a chat can contain both “I usually start technical reviews with a diagram of boundaries and data flow” and “use green just for this booth.” The standing direction can guide a future briefing. The color instruction applies to one booth. An old intention also needs evidence that work remains.

## Progress and retries

One iCode process at a time reviews a shared library. After each successful batch iCode saves coverage fingerprints locally. Excerpts remain in their original stores, apart from quotations attached to review candidates. The foreground memory write lock remains available during inference.

Covered excerpts are skipped, including batches that produced no suggestion. The weekly pass keeps isolated excerpts available as comparisons. New evidence can reopen an old memory through a direct reference, a shared decision topic, or several specific cues matching its situation. **Some sources need a retry** leaves completed work covered. Use **Review now** to try again or wait for the next cycle. Unverifiable output, changes to a source during analysis or an unreadable knowledge page leave that work pending.

## Keep reviewing with the TUI closed

Run `icode memory dream --watch` in another terminal and leave that process running. To enable the feature at the same time, use `icode memory dream --enable --watch`. For a single backlog pass, run `icode memory dream`. These commands share settings, checkpoints and the worker lock with the panel.

The watcher uses the model selected at startup. After changing models, restart the command to resume with the new selection.

`icode memory dream --status` displays the setting, the earliest next weekly start in UTC and the last recorded pass without contacting a model. The fields `total` and `completed` count sources, `batches` counts successfully reviewed batches, `proposed` counts newly created review candidates and `errors` counts errors pending retry in that pass. Stop the watcher with Ctrl+C. Checkpoints survive closing all iCode processes.

## Updating methods, connecting existing memories, and repairing evidence

Suppose a published method checks notification recipients after a routing change. A later trial finds a stale recipient cache by swapping the owners of two tickets and replaying the batch. Dreaming can propose an update to the existing method. In **To review**, compare the previous text, the reason and the page preview. **Update method** publishes a new version under the original ID. Other sections and their anchors stay intact. Different methods for one choice can share a decision topic. Filtering by that topic in the active view shows their conditions and exceptions side by side in the list.

An existing note about archive-only exports can become an exception to the routing rule. **Add relationship** updates the link while retaining the original wording, source and page. When the base rule matches a task or upcoming action, its compact advice can carry up to two exception summaries. The agent can look up a referenced ID for details. Ask it to use `organize_memory(propose_link)` to propose a connection on demand.

Dreaming gives methods in the review queue priority. It compares the disputed method with current source versions and attributable corrections and can propose narrower conditions, replacement evidence or retirement. Approval checks the reviewed versions again. **Apply repair** publishes the corrected method. **Retire original method** archives it with its history. A method can stay in review when evidence is insufficient. Dismissing a proposal leaves the original in place.

For a method that depends on project configuration, ask the agent to derive the method and bind a named project-relative file such as `routes.yaml`. iCode stores its relative path and SHA-256. The limit is 2 MiB for one regular file. Changes or an unavailable file suspend dependent advice. Dreaming does not send the file contents to the model. Inspect the new configuration in iCode and request a revision of the original method with a new binding. Acceptance verifies the file again.

When a recalled method changes an action and a check measures the result, the agent can attach a short, attributable quote from this turn's tool output to its applied report. Activity shows the action and observed result. Dreaming can connect the exact memory version to the outcome when the quote can still be matched in the saved iCode chat. Model-reported use, observed output and explicit user endorsements retain their own attribution.
