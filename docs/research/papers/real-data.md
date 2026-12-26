# Real workplace-like data: what exists, what we downloaded, how to test on it

Track `real-data`. Work done 2026-12-26 and 27. Counts marked **[measured]** come from the downloaded slice; I judged question quality alone, so treat those rates as rough.

## Conclusions

1. **Use OpenStack Ironic as the main corpus.** It is the only candidate I found with chat, meeting notes, mailing list, issue tracker, code review, specs and governance records all readable without an account. We now have two years of it (2021-2022), 500 MB.
2. **The links between sources are real but uneven.** 1,037 of 2,191 code reviews (47%) are referenced from at least one other source; 233 from two or more. Only 3% of human chat messages contain a cross-source link. **[measured]**
3. **Natural questions with cited answers exist, but need manual checking.** The slice gives 853 candidates. I estimate about 370 are genuine, and about 110 of those have the cited evidence inside the slice. That supports a 100-300 question set if a person writes the missing types.
4. **Do not redistribute the raw slice.** Specs and governance documents are CC BY 3.0. I found no stated licence for the chat logs, list posts, StoryBoard text or review comments. Publish question IDs, links, our own labels and a download script instead.
5. **Rust is the best second corpus, once its admins agree to a chat export.** Its forum licence is the clearest of all (MIT/Apache-2.0 for posts since 2020-07-17), but Zulip's own instructions say to have admin permission before bulk download, so I did not download it.
6. **This will not test permissions, and models may have memorised it.** Everything is public, and old enough to be in training data. Run every model without retrieval as a control.

## Candidates checked

| Candidate | Sources and size seen | Access without login | Licence and terms | Verdict |
|---|---|---|---|---|
| **OpenStack** (Ironic, governance) | IRC logs, meeting minutes from 2012 (Nova), list, StoryBoard, Gerrit, specs, governance | Static files, mbox export, two REST APIs. [robots](https://meetings.opendev.org/robots.txt): 2 s crawl delay | [Policy](https://governance.openstack.org/tc/reference/irc.html) says all channels are publicly logged. Specs and governance CC BY 3.0. No licence found for messages | **Chosen** |
| **Rust** | Zulip (about 200 web-public channels), forum (8,759 topics, 154,109 posts), RFCs, minutes, team repo, GitHub | [Zulip instructions](https://rust-lang.zulipchat.com/llms.txt) allow anonymous reads, at most 5 requests per 10 s | [Forum terms](https://internals.rust-lang.org/tos): MIT/Apache-2.0 since 2020-07-17, CC BY-NC-SA 3.0 before. [Zulip terms](https://zulip.com/policies/terms) restrict content use; archives need owner approval | **Second; ask first** |
| **Python** | Forum (18,839 topics, 300,463 posts), PEPs, lists, GitHub | Discourse JSON, git | [Forum](https://discuss.python.org/tos) CC BY-NC-SA 3.0; PEP 1 is public domain/CC0 | Good for "why"; no open chat checked |
| **Apache Kafka** | Dev list since 2011, wiki (KIPs), Jira, GitHub | List and wiki APIs work. [Jira robots](https://issues.apache.org/robots.txt) disallow unlisted bots | [Archive policy](https://www.apache.org/foundation/public-archives.html) says posts are public without conditions | Usable without live Jira |
| **Public Jira Dataset** | 2.7M issues, 9M comments, 1,822 projects | [Zenodo](https://zenodo.org/records/15719919), 5.8 GB zip | CC BY 4.0, user records anonymised | One source only; too big for this budget |
| **Kubernetes** | Slack, GitHub, KEPs, meeting notes | [Slack archive](https://github.com/kubernetes/community/blob/main/communication/slack-guidelines.md) is official, but its Drive link now asks for sign-in | Repos Apache-2.0; no archive licence checked | Blocked by login |
| **GitLab** | Handbook, issues, merge requests | Issues API works anonymously (500-request limit seen) | Handbook repo licence file is MIT-style; issue-text terms not established | No open internal chat |
| **Mozilla** | Bugzilla, Matrix, Phabricator | Bugzilla REST works, but [robots](https://bugzilla.mozilla.org/robots.txt) disallow most paths with a 30 s delay | Bug-text licence not established | Not pursued |
| **Wikimedia** | Phabricator, Gerrit, wikis, chat logs | Phabricator API needs a token; robots disallow it; the old dump URL returned 404 | Wiki text CC BY-SA 4.0 | Tracker blocked |
| **IETF** | Mail archive, minutes, 164,674 Datatracker documents | Open API; mail search and export disallowed by robots | [Trust terms](https://trustee.ietf.org/documents/trust-legal-provisions/tlp-5/) restrict modified versions | Standards work, less like a company |

I searched for an existing benchmark built on real, linked chat, tracker and document data and found none. That was two web searches, not a systematic review.

**Personal data.** All of these name real people. The normalised slice removes email addresses but keeps nicknames, because ownership questions need them; raw files still contain addresses. Keep the slice local, publish roles instead of names, avoid questions about a person's behaviour, and honour removal requests.

## The slice

Location: `C:\Users\manas\AppData\Local\Temp\claude\s\218274979183\scratchpad\real-data` (temporary; copy it somewhere durable to keep it). Scripts are beside it in `real-data-scripts`: `fetch.py`, `build.py`, `mine.py`, `graph.py`. The slice was fetched one request at a time per job, with at least 2 seconds between requests.

| Source | Records | Containers | Containers with a cross-source link | Links that resolve inside the slice |
|---|---:|---:|---:|---:|
| Chat, human | 80,949 messages | 584 days | 83% | 57% |
| Chat, bots | 12,981 messages | not counted | not counted | 56% |
| Meetings | 89 minutes | 89 | 79% | 74% |
| Mail (all OpenStack) | 12,013 posts | 12,013 | 21% | 19% |
| Issues | 9,154 items | 3,651 stories | 17% | 41% |
| Code review | 32,666 items | 2,191 changes | 27% | 92% |
| Docs, specs, governance | 1,679 files | 1,679 | 14% | 46% |

"Cross-source" means a link to a different one of these six source types. Links to code, CI, etherpads and Launchpad are excluded.

| Item | Referenced by 1+ other source | 2+ | 3+ |
|---|---:|---:|---:|
| Code reviews | 1,037 | 233 | 26 |
| Stories | 388 | 86 | 23 |
| Documents | 136 | 44 | 11 |
| Mail posts | 68 | 29 | 3 |

**Ownership and reversals are present.** Governance history has 235 changes to a team's listed lead between June 2020 and December 2022, vacancies included. Ironic's changed on 2021-09-08 and 2022-09-21. The slice also has 256 abandoned changes and three merged Ironic reverts.

**Gaps**
- Launchpad is missing. Its robots file names Claude agents, so I stopped. Many mail answers cite it.
- Etherpads are missing because robots disallow them. They hold planning notes behind many decisions.
- Issue comments cover 436 of 3,651 stories: those updated since 2021 and created before 2023.
- Mail covers all of OpenStack, but reviews cover four repositories. That explains the 19% mail resolution rate.
- 66 of 730 days have no chat messages; 39 had no log file.
- Documents are frozen at the end of 2022, not at each question's date. For example, the page cited for "clean failed" nodes had become a redirect stub, and a cited spec had moved.
- IRC has no threads or reactions, so it is only partly like Slack.

## Real questions with cited answers

A candidate is a question followed by another person's reply containing a project link.

| Where | Candidates | Evidence in slice | Genuine in my sample | Estimated genuine |
|---|---:|---:|---:|---:|
| Chat, reply names the asker | 234 | 107 | 27 of 60 | 105 |
| Chat, question named the replier | 116 | 54 | 9 of 30 | 35 |
| Mail, first post in thread | 205 | 23 | 11 of 22 | 100 |
| Mail, later post | 240 | 39 | 10 of 25 | 95 |
| Code-review comment | 58 | 23 | 12 of 20 | 35 |
| **Total** | **853** | **246** | | **about 370** |

The samples are small. Taking each row's 95% interval at its extreme gives about 240 to 520. "Genuine" means the link helps answer the question; it does not mean the evidence is complete. Pairing any nearby question and link was mostly noise, so I dropped that rule.

### Fifteen examples

Questions are lightly shortened and names removed. I opened the evidence for all 15. Full links are in `real-data-samples.jsonl`.

| # | Date | Asked in | Question | Evidence | Type |
|---|---|---|---|---|---|
| 1 | 2022-01-11 | Chat | Is there a way to set http_proxy on the deploy agent? | Agent driver docs | Lookup |
| 2 | 2022-07-04 | Chat | Will this check that the node actually boots after being asked to PXE boot? | PXE timeout docs | Lookup |
| 3 | 2021-11-16 | Chat | Which log file has information about what I saw on the IPMI console? | Troubleshooting docs | Lookup |
| 4 | 2022-03-14 | Chat | How do you override the IPMI protocol version per node? | IPMI driver docs | Lookup |
| 5 | 2022-04-13 | Chat | What's going on with git? Is CI not cloning? | Mail, same day | Why |
| 6 | 2021-01-06 | Chat | Are there plans for known_good_state and clear_job_queue clean steps on idrac + redfish? | Story 2007617 | State |
| 7 | 2022-02-03 | Chat | What list was this email on? | Mail, 2021-11-16 | Lookup |
| 8 | 2021-01-19 | Chat | Does this patch fix the virtual media issue you mentioned? | Review 770270 | Lookup |
| 9 | 2022-07-15 | Mail | Can I force an updated redfish_password to take effect? | Reviews 820588 and 832860 (second outside slice) | Multi-source |
| 10 | 2022-07-01 | Mail | Who should own project-specific stable-maint groups? | Governance resolution, 2021-09-23 | State |
| 11 | 2021-03-23 | Mail | How do I make "clean failed" nodes available again? | State docs (now a stub) | Lookup |
| 12 | 2021-09-14 | Mail | Can we depend on Kea, given its MPL 2.0 licence? | Governance licensing page | Lookup |
| 13 | 2022-06-09 | Mail | Are service-to-service roles on the backlog? | Access-control goal, phase 2 | State |
| 14 | 2021-06-25 | Review | Is the EventTypes field even needed? | Chat discussion, same day | Why |
| 15 | 2021-03-01 | Mail | Ubuntu 18.04 or 20.04 for production? | Tested runtimes for three releases | Multi-source |

## Proposed test set: 200 questions

Start with 200 and grow to 300 if the first round is stable. At a 50% score, the 95% margin is about ±10 points with 100 questions, ±7 with 200 and ±6 with 300.

| Type | Count | Where questions come from |
|---|---:|---|
| Lookup | 60 | Mined |
| Multi-source | 45 | Mined, plus items referenced by two or more sources |
| Current state | 35 | Ownership changes, abandoned or replaced changes, moved docs. Ask some at two cutoff dates with different answers |
| Why | 35 | Mined review and mail questions, plus reverts and abandoned changes |
| Unanswerable | 25 | Questions asked before the answer existed, false premises, and unanswered posts that pass a search |

Aim for at least 120 mined questions. Report mined and written questions separately.

**Build each question**
1. Set a cutoff at the time it was asked. Index only what existed then, using git history for documents.
2. Hide the answering message, everything later in that thread, and any quotes of it. Otherwise the system just finds the reply.
3. Make the question stand alone with the fewest added words. Keep the original beside it.
4. Store the short answer as separate facts, each with its evidence ID and exact passage.

**Check the labels**
1. Claude can filter candidates but not set the final label.
2. Two people independently mark answerability, facts and evidence. A third settles disagreements. Report agreement, and rewrite the guide if kappa is below 0.7 (my threshold).
3. Pool the top 20 results from BM25, dense, hybrid and an agent, hide which system found each, and judge them all. The original link is rarely the only valid evidence.
4. For unanswerable questions, two people must also search by hand. A missing reply proves nothing: 449 question-bearing thread starts have no reply in the slice, and those are candidates only.
5. Recheck a random 10% at the end and publish the error rate.

**Avoid favouring keyword search**
- Never select or drop a question because one retriever found or missed its evidence.
- For written questions, show the writer the event, not the evidence text.
- Record weighted word overlap between question and evidence, and report scores by overlap quartile.
- For 50 questions, add a paraphrase without IDs, option names or copied phrases. Report the score change.
- Keep natural exact-term questions. People do ask that way, so removing them would bias the test towards embeddings.

**Run it fairly**
- Run each model with no retrieval. Report questions it already answers separately.
- Split by time: tune on 2021, test on 2022. Keep a thread within one split.
- Compare systems on the same questions, resampling by thread.
- Score answer facts, evidence and refusals separately.

## Next steps

1. Someone on the team must ask the Rust admins, and check with OpenInfra, before any message text is published. I contacted nobody.
2. Add the repositories most cited in mail (Nova, Neutron, Cinder) to raise evidence coverage.
3. Label a 40-question pilot with two people before committing to 200.

## Process notes

- Early repository-metadata checks used the machine's signed-in `gh` tool. I then switched to anonymous access; the slice itself used no login.
- I made one Launchpad API request before reading its robots file, one Jira request that returned 503, and a few single Bugzilla API requests while checking access. None of that data is in the slice.
- `real-data\alt` holds 81 MB of anonymous Rust and Python git clones. In them, 263 of 749 PEPs carry a link to the decision that resolved them: a ready source of "why" questions.
