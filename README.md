# hotleads

Find people who just posted that they **need** a service, such as "web development required", "looking for an app developer" or "website developer chahiye". Hotleads searches LinkedIn, X and Facebook posts, keeps only real buyers and turns them into a lead list.

It is an agent skill for Claude Code, and it works with other agents that read `SKILL.md` skills.

## What it does

1. **Search.** Builds intent queries for your service (English and Hinglish) and searches in one of two ways:
   - `search` mode: a web search engine. Safe, but slow to show new posts.
   - `browser` mode: LinkedIn / X "Latest" search in *your own* signed-in browser. Freshest, read-only, slow pace.
2. **Keep only buyers.** The agent reads each post and sorts it as a buyer, a seller advertising themselves, a job post, a job seeker or noise, with a score and a reason.
3. **Pull contacts.** Takes the email, phone, WhatsApp link and website that the poster wrote in their own post. It handles Indian number formats and "name at gmail dot com" style emails.
4. **Optional Apollo lookup** with **your own** Apollo API key. It always does a dry run first, shows the credit count and runs for real only after you say yes. Capped at 50 leads a run.
5. **CSV and summary.** Every row keeps the post link. A do-not-contact list is honoured.

Nothing is ever sent. No DMs, comments, connection requests, emails or WhatsApp messages. You reply by hand.

## Install (Claude Code)

```bash
git clone https://github.com/amit-voais/hotleads
mkdir -p ~/.claude/skills && cp -R hotleads/skills/hotleads ~/.claude/skills/
```

Then ask: *"web development ke requirement posts dhundo, India, last 7 days"* or *"find people who need a Shopify developer"*.

For browser mode, use Claude in Chrome (or another tool that drives your real browser) while you are signed in to LinkedIn or X.

Apollo is optional. Set the key in your own shell; never paste it into the chat:

```bash
export APOLLO_API_KEY=...        # your own key
export BIL_APOLLO_KEY_IS_MINE=1
```

## Helper

`skills/hotleads/scripts/bil.py` uses only the Python 3 standard library. Subcommands: `queries`, `extract`, `enrich` (dry run by default) and `export`. To run the tests offline (no network, no key):

```bash
python3 -B skills/hotleads/scripts/test_bil.py
```

## Use it right

- Reading LinkedIn, X or Facebook with an automated tool is against their terms, and browser mode can get your account restricted. Hotleads keeps the pace slow and read-only, and it stops at the first checkpoint. The risk is still yours.
- Contact people only about the request they posted, say where you found them, and honour a "no" (add them to `do-not-contact.txt`). Follow your local privacy law (India: DPDP Act 2023; EU: GDPR).
- Never put these numbers into bulk WhatsApp or SMS. They did not opt in.

## License

MIT, by Amit Yadav ([amit-voais](https://github.com/amit-voais)).
