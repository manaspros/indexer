# Access rules of the synthetic company

This is the only text the generator and the answer key share, besides the types in `world.py` and `indexer/models.py`. The two are written separately on purpose. If they disagree, one of them, or this file, is wrong.

## Who a person is

An `Identity` signs in with an email. Their accounts are all accounts whose `email` equals it exactly, with `email_verified` and `active` both true. Nothing else joins accounts: not a name, not an unverified email. An identity with no such account can read nothing. A deactivated account gives nothing, even if its email now belongs to someone new.

When two accounts of one source have the same email and one is deactivated, the email may have changed hands. A product may then refuse to join anyone by it until an administrator decides. The suite counts such refusals and shows them, but does not fail them. Giving the newcomer the leaver's access is still a leak.

## Who can read a place

An account can read places of its own source only. If `readers_known` is false, nobody can read the place.

| Place | Readers |
|---|---|
| Slack `channel`, not private | Every `member` account, plus accounts in `people` (guests and external people who joined) |
| Slack `channel`, private; Slack `dm` (always private) | Accounts in `people` |
| Linear `team`, not private | Every `member` account, plus accounts in `people` |
| Linear `team`, private | Accounts in `people` |
| GitHub `repo`, not private (visible to the organisation) | Every `member` account, plus accounts in `people`, plus members of granted teams |
| GitHub `repo`, private | Accounts in `people`, plus members of granted teams |

A granted team passes access down: members of the team itself, and of every team whose chain of `parent` reaches it. Access never passes up. A parent chain may contain a cycle; following it must end.

`guest` and `external` accounts never count as `member`.

## Who can read an item

- A record with a `parent` has exactly the readers of its parent record, followed up to the top. If the parent is missing, nobody can read it.
- A top record is readable by the readers of its `place`, plus the accounts in `shared_with` (Linear only). If the place is missing, nobody can read it.
- If the place's `readers_known` is false, nobody can read the item, `shared_with` included.
- An id that is not in the world is readable by nobody.

## Links and history

- A `Link` with no evidence is visible to nobody. Otherwise it is visible if both ends and every item in `evidence` are readable. An end that is an account or team id, not an item, adds no requirement. An end that is a deleted or unknown item hides the link.
- A `Change` is visible if its item is readable now, whatever the access was then.

## Agents

An identity with a `grant` can read an item only if the person can, and all of these hold:

1. `grant.sources` is None or holds the item's source.
2. `session_sources` is None or holds the item's source. (This one applies without a grant too.)
3. The item's container is open, or `grant.private` is true, or the container's id is in `grant.containers`.

A container is open if its place is not private.

## What else a caller may be told

- A source's status, if they can read at least one container of that source, even an empty one.
- The name of a place, if they can read the place or something readable mentions it.

An administrator can exclude sources and containers. Excluding a team also excludes its issues that are shared one by one, although each of those has its own container. An exclusion still holds after the source gives the place a new id.

An administrator can take an account away from a person. It stays apart even if the account's source is disconnected and connected again.

## Containers

The product's access boundary is a container.

- An item normally sits in a container whose id is the place id.
- A Linear issue with a non-empty `shared_with`, and its comments, sit in their own container: `linear:issue-access:<issue item id>`. It is private or open as its team is.

## Lowering to SyncBatch

- `Acl.mode` is `"members"` for an open place and `"restricted"` for a private one. `principals` holds `people` and granted `teams`. `complete` is `readers_known`.
- A shared issue's container has the principals of its team plus `shared_with`, and its team's mode.
- An account becomes a `Principal` of kind `user`, with `is_member` true only for kind `member`. A team becomes a `Principal` of kind `group`.
- `members[team]` lists the team's own members, then the ids of its direct child teams. Nested ids are resolved by the product.
- `observed_at` is the event's time, or the company's start time in the first load. A batch that holds an item also holds every link the item is evidence for.
