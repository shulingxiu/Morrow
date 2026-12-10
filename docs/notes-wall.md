# Notes wall

Notes use the existing household authentication. The wall groups letters by month,
shows the current author name, and opens a paper reader. A new assistant letter
opens inline from the navigation before entering the wall. Read receipts identify
the exact letter, so a newer arrival remains unread.

The `notes.author` SQLite column defaults to `assistant` for older notes. Room
messages use `user`: saving edits the pending mirror, withdrawing removes that
mirror, and delivery detaches it while preserving the archived paper. Old root
room runs are imported once; recovery attempts do not duplicate their letters.
Deleting a wall copy never edits a pending room message. The wall's **+** button
creates independent user letters. The assistant's `read_note` tool can read
both authors, filter for unread user letters, and page through older ones.
At a Room wake, up to the five newest unread wall letters are delivered in
chronological order; older unread letters remain available through the tool.
Only letters actually read are marked, independently of the user's receipts
for assistant letters. Door-message mirrors are not delivered a second time.

ZIP backups retain author and delivery state. Older backups retain their prior
behavior. The optional cloud snapshot payload includes `notes[].author`,
`notes[].source`, and `notes[].ai_read_at`. Existing cloud installations must
add these fields and include them in the `nook_apply_snapshot` notes insert
before relying on cloud round trips for user-authored letters and read state:

```sql
alter table public.nook_notes
  add column if not exists author text not null default 'assistant',
  add column if not exists source text not null default '',
  add column if not exists ai_read_at text;
```

If the existing RPC explicitly enumerates note columns, include `author` in its
insert/select with `coalesce(value->>'author', 'assistant')`,
`coalesce(value->>'source', '')`, and `value->>'ai_read_at'`. Without these
RPC changes, restored wall notes cannot retain their delivery state. Preserve its existing
transaction, authorization, and RLS model. No remote schema is changed by the
application's local SQLite migration.
