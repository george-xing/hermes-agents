# BofA Alaska/Atmos offers and monthly bonus review

Added at the user's request on 2026-10-30. Chase card selection (every card in
the card switcher) is handled by `Bank("chase").activate()`; this file
covers the two parts that stay agentic.

## BofA: Alaska / Atmos Rewards

### Pop-ups after login

BofA can put a modal over Accounts overview after login. From 2026-11-02 to
11-05 it was "Welcome to Online Banking / It's time to review your customer
profile information" with **Review your info** and **Remind me later**. Call
`bank.clear_interstitial()` right after `submit_login` returns `signed_in`
and again before each navigation to Rewards & Deals. It is read-only when
nothing is showing (`clear`). For a known prompt it clicks one dismiss control
("Remind me later" first, then "Not now", "Skip", "Close"/X), waits up to 10 s
for the dialog to go, records `interstitial={title, action, dismissed}` and
returns `dismissed`. An unknown pop-up, one offering only Review / Continue /
Update / Confirm, or one that stays after the dismiss returns
`interstitial_blocked`: it is recorded with its title and button labels,
nothing is clicked, and you sign out. Never work around it with your own click;
the roundup tells the user what to clear by hand. New prompts are added to
`INTERSTITIAL_TITLES` in `cards_journal.py` only after the user agrees.

### Offers

After `submit_login` returns `signed_in`, call `bank.open_deals()`. It clears
known pop-ups, follows only BofA's own Cash Back Deals redirect
(`secure.bankofamerica.com/myaccounts/brain/redirect.go?target=offers…`) and
waits up to 45 s for offer tiles (`[data-testid^="offerTile-"]`, Daily
Essentials `small-upside-offer-` / `gridUpsideOfferTile-`) or an explicit empty
state. It returns `{status, reached, tiles, sections_loading, reason}`.
During that same 45 s budget it scrolls each unresolved section into view,
one per poll, and records `deals_scroll_visits`. It cycles among sections so
one stuck section cannot prevent the others from loading. This is needed when
Chrome renders normally: on 2026-11-15/16 the shim correctly stayed native,
but Brands You'll Love, Local Dining Deals and Activated by You were below
the viewport and never fetched. Scrolling clicks no offers.

Why it needs a shim (diagnosed 2026-11-10): the cards Chrome sits behind the
mini's lock screen, so its tabs are `hidden` and never render. The Deals site
fetches each section's offers only once an IntersectionObserver reports the
section on screen, and requestAnimationFrame never runs either. So every
section stayed "Loading …" (2026-10-30, 11-05, 11-09) although the site had
accepted the BofA session (it showed the reward balance). `open_deals()`
registers `DEALS_SHIM_JS` on the bank tab's CDP session for this one
navigation and removes it in `finally`. On `deals.merchant-rewards.com` and only
while the page is hidden or native animation frames stall, it reports observed
elements as visible and drives animation frames from a 16 ms timer. It overrides nothing else and makes no
network or DOM changes. Chrome only runs such a script on a session with the
Page domain enabled; the first live try (2026-11-13) skipped that and the shim
never ran, so `open_deals()` now enables it first.

Every `open_deals()` writes `<journal>-deals-diag.json` next to the run
journal and a one-line `deals_diag` summary in it. The file holds the frame
tree with origins, per frame the visibility, whether the shim ran and how many
observers it saw and fired, the DOM state of each "Loading" section, XHR/offer
requests (origin and path only, method, status, timing), and console errors.
No cookies, headers, query strings or input values are captured. When the page
does not load, the roundup carries the summary line; read the file before
changing anything. `js(...)` clicks on BofA's menu links did not navigate
(2026-11-09); never navigate there by hand.

The partner site (BankAmeriDeals, Accounts overview → Rewards & Deals → Cash
Back Deals) is reached only through that redirect. Do not open it directly,
never inject bank credentials into it, and treat a loaded shell or a recognized
card as neither eligibility nor zero offers.

Activation on the Deals site has not been verified live yet. Its API activates
with `PUT /activate-offer/<id>` behind an "Activate" button that turns into
"Activated". A tile opens the offer details. Inspect read-only first, then use
`activate_one` with a `verified_js` that reads that offer's DOM state
("Activated" on its own control). Never wait on animations.

### Read details before deciding an offer is blocked

The hub tiles contain a headline and an icon badge, not the terms. On
2026-11-14/16 the agent stopped at these tiles with "terms not visible" instead
of opening the details. After the sections load, collect the distinct
`a[data-testid^="offerTile-"]` links, their text and badges. Their observed
hrefs are same-origin `/offers/<id>` detail pages. Within the session opened
by `open_deals()`, use `goto_url` on those exact observed detail URLs to read
the current terms and control labels. This is navigation, not activation;
never guess IDs, follow merchant links, or click Activate & shop to read terms.
Batch a few detail reads per call and retain the inventory so returning to the
hub is unnecessary. Poll for the matching detail page's text after navigation;
a previous offer's text or a Loading shell is not evidence for the next offer.

Badge class fragments observed on 2026-11-14 are `autoEnrolledBadge`,
`activateBadge` and `shopBadge`. These help prioritize detail reads; an icon
or class name alone does not establish eligibility or activation. The details
can explicitly say **Your offer is active** even when the tile has an activation
badge (observed 2026-11-15). Count that as already active, never as a new
activation. Paramount+ and BJ's had **Activate & shop** and activation-relative
45-day terms; defer them under the existing link/timer policy. Read the current
terms each run rather than assuming those merchants keep the same offers.

If details still cannot be read, record `review_note` with the specific missing
evidence and leave the issuer partial. Missing terms on the hub alone are a
reason to open the details, not a reason to end the review.

Alaska branding may appear as Atmos Rewards: verify the card and masked last
four. George confirmed on 2026-11-30 that the Atmos Rewards Ascent Visa
Signature (…2567) is his only Bank of America card, so an offer on this
login's Deals site is for that card unless its terms name another card or
exclude co-branded travel cards. Do not leave the review partial only because a
detail page doesn't repeat the card. Travel merchants may exclude travel co-branded cards. If enrollment,
account linking, location permission or unrelated consent is required, report
the action needed; do not change preferences to expose more offers.

Classify each offer from its current terms **before** any click:

| Observed type | Scheduled behavior |
| --- | --- |
| Ordinary card-linked; activation required; no activation-relative timer or shared slot limit | Activate once with `activate_one`, verify an explicit Activated / Ready to use state. |
| Auto Activated / already active | No click; reported separately from new activations. |
| Daily Essentials, short activation-relative timer, or limited activation slots | Defer until the user is shopping; never bulk activate overnight or deactivate existing deals. |
| Upside gas/grocery tile (no `/offers/` link; listed in `open_deals()`'s `upside_tiles`, e.g. "Activate \| BP \| Gas \| 13¢/gal") | Per-visit claim at a station or store: defer each with reason "Upside per-visit offer" without clicking. They count as classified. |
| Shop Now / Must Use Link / merchant-fulfilled / coupon | Report useful new requirements; visiting a link is not an activation. Do not shop. |
| Unclear terms or card eligibility | Do not activate; record what needs clarification. |

Public terms describe Daily Essentials as four hours after activation, up to
five active at once, location dependent and absent from Search and My
Activated Deals. Offer-specific terms take precedence. No displayed expiration
is not proof of a timed deal.

To activate an ordinary offer, after inspecting its control and success state:

```python
bank = Bank("bofa", JOURNAL, harness=globals(), turn=TURN)
print(bank.activate_one("bofa::<masked card>::<offer id>", "<observed button selector>",
                        "<read-only JS that is true only once this offer shows Activated>",
                        merchant=..., deal=..., offer_id=..., card_id=..., expires_at=...,
                        minimum_spend=..., reward_cap=..., offer_type="card_linked"))
```

It reserves the key, clicks once, waits 3–6 s and polls 15 s. Stop on any
status other than `verified`. Without a stable offer id, build the key from
observed merchant, deal, expiration and scope. Never invent an account number.

`sign_out()` returns to BofA's accounts overview first when the tab is still
on the Deals site, which has no sign-out of its own.

Record the rest with the journal (`from cards_journal import Journal`):
`journal.issuer("bofa", deferred=[{merchant, deal, reason}, ...])` for
policy-deferred offers, `journal.issuer("bofa", already_active=[{offer_id,
merchant, deal}, ...])` for distinct offers explicitly shown as active, and
`journal.issuer("bofa", offers_done=True)` only
after every visible offer was classified and nothing was unreadable. Then call
`sign_out()`; without `offers_done` the issuer ends `partial`. Correctly
deferred offers do not make an otherwise complete review fail; an unreadable
offer, uncertain eligibility, endless Loading or an uncertain click does.

## Monthly targeted spending bonuses

On the first successful check each calendar month (America/New_York), before
signing out, review the Amazon Visa and BofA card's authenticated offers or
rewards area for targeted spending/category bonuses. If the month began with a
blocked login, do it on a later day. Before reviewing, read earlier journals
for that issuer/card/month: `checked` suppresses another review;
`action_required` is carried into this journal without a new submission.

For Chase, `https://www.chase.com/mybonus` is the official Spend and Get entry
point, only after the core card offers are complete. Treat any submission as
potentially activating: reserve it first (`journal.reserve_offer`). If it needs
card details or personal information the native vault workflow cannot supply,
report the link for a manual check. Never ask for or retrieve a full card
number, and never claim a bonus from examples or another card.

Auto-enroll only a free, clearly identified rewards promotion for the in-scope
card with readable terms and no purchase, account change, fee, redemption or
financing agreement. Record the bonus, eligible spending, threshold, cap,
exclusions, enrollment deadline and earning period. Enrollment is not earning;
never recommend extra spending to chase it.

Persist `journal.issuer(issuer, bonus_review={"month": "YYYY-MM", "status":
"checked" | "action_required", "card_id": "masked label", "note": "..."})`.
A review that fails to load is partial, not checked. A manual-only check does
not fail otherwise complete daily activations; the roundup prints the note.

Amazon's standard purchase rewards need no activation. Do not confuse ordinary
rewards, portal shopping, welcome bonuses or financing offers with card-linked
offers.

## Official references (checked 2026-10-30)

- [BofA deals and current deal types](https://promotions.bankofamerica.com/en/deals)
- [Chase Offers: card-specific activation and account switching](https://www.chase.com/personal/merchant-offers/faqs)
- [Chase Spend and Get](https://www.chase.com/mybonus)
