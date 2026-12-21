# Photo trimming — how FaceID keeps a gallery healthy

> **TL;DR** — Recognition quality depends on *diverse* reference photos, not *many*.
> When a person goes over the photo limit, FaceID sets aside the photo that is **most
> similar to all the others** (the most redundant one), so unusual angles are always
> kept. Nothing is deleted silently — set-aside photos stay visible on the person card
> and can be restored with one click.

## Why a limit at all?

Every reference photo you assign to a person becomes a point the recognizer compares
against. More points is **not** automatically better:

- **Imbalance biases matching.** If Alice has 200 photos and Bob has 5, a borderline
  face is far more likely to be called "Alice" — simply because she has more chances to
  score a lucky match from an odd angle. A cap keeps people on a level playing field.
- **Redundancy adds nothing.** Thirty near-identical front shots don't help recognition
  more than five do — they just take up the budget that a side profile or a low-light
  shot could fill.

So FaceID bounds each person to a photo cap (default **40**, adjustable in **Settings →
Max photos per person**) and spends that budget on *variety*.

## What gets trimmed, and why that's the right one

When adding a photo would push a person over the cap, FaceID computes, for every photo,
how similar it is to all the others of that person, and sets aside the one with the
**highest average similarity** — i.e. the most redundant.

Concretely (real numbers from a test gallery, similarity 0 = unique … 1 = identical):

| Photo | avg. similarity | fate |
|---|---|---|
| rare side angle | 0.04 | **kept** (very different from the rest) |
| unusual lighting | 0.05 | **kept** |
| another front shot | 0.34 | **set aside first** (redundant) |
| yet another front shot | 0.34 | set aside next |

The effect: your 30th near-identical front photo is the first to go, while the one good
profile shot is protected. This is exactly what you want for recognizing someone from
different viewpoints.

There's a second safety net on the way *in*: a genuinely new photo is only stored if it
adds something — a near-duplicate of one you already have is skipped before it's ever
saved.

**Three photos of every camera always stay in use** (7.6.14). The match score is the average
of a person's three closest photos, and the closest ones normally come from the same camera.
With many cameras a person may therefore go over the limit. Photos without a camera (uploads)
count as one group.

## Nothing disappears silently

Trimmed photos are **not deleted**. They move to a "set aside" area shown on the person's
card (desaturated, under a `✂︎ SET ASIDE` label). For each one you can:

- **↩ Restore** — bring it back into the active gallery (allowed even if it briefly puts
  the person over the cap; you decide, not the algorithm).
- **× Delete** — remove it for good, once you're sure it's redundant.

Lowering the cap in Settings trims everyone down to the new number **immediately**, so
you can see exactly what moved and undo any choice you disagree with. Raising the cap
does *not* auto-restore — bring photos back yourself, so nothing reappears unexpectedly.

## Practical tips

- **Poor recognition from one angle?** Add a photo taken from *that* angle. Being unusual,
  it scores low similarity to the rest and is automatically kept.
- **Want more/fewer references per person?** Change **Max photos per person** in Settings.
  Higher keeps more variety but costs a little RAM/CPU; the default of 40 is plenty for
  a household.
- **Curating by hand?** Restore the set-aside photos you want, delete the ones you don't —
  the cap only acts on *new* additions, so a gallery you've hand-tuned stays as you left it
  until you add more.

## Two kinds of duplicate

**Remove duplicates** looks for two different things, because they need different tools:

1. **The same image twice** — the same image file stored under two names. The two entries may
   carry different face vectors, so such a reference can't be judged on its own. One of them
   is set aside. Two pictures that only look alike are not copies.
2. **Near-identical faces** — detected by embedding similarity, with the sensitivity
   slider (see below).

## Removing duplicates on demand

The per-person cap only acts when you go *over* it. But even under the limit, several
near-identical photos add nothing to recognition. **Settings → Remove duplicates** scans
every person and sets aside photos near-identical to one you already have:

- A slider controls how strict "near-identical" is, with a preview of how many photos would
  be set aside. It starts at **0.90** (7.6.14; 0.65 before). Two useful photos of one person
  from one camera are often more than 0.65 alike, so the old value removed photos that
  recognition needs.
- A camera's last three photos are never set aside, whatever the slider says.
- Of each too-similar pair, the **more redundant** one is set aside, so a diverse set
  always remains.
- Everything goes to the set-aside area — fully reversible.

It's a button, not an automatic step: you decide when to compact a gallery.

## Only you delete

FaceID never deletes a set-aside photo by itself (7.6.14; before, it kept the newest ten and
deleted the rest). They are small files, and they only appear when somebody adds, limits or
cleans up photos. Delete the ones you don't need on the person's card.

Note: recognizing a face live does **not** add it to the gallery — only *you* do, by
assigning or uploading. Walking past the camera costs nothing in storage.

## Under the hood

- Similarity is cosine similarity between L2-normalized ArcFace embeddings — the same
  512-dimensional face vectors used for recognition itself.
- "Most redundant" = highest mean cosine similarity to the person's other embeddings.
- Set-aside photos and their embeddings live in `data/persons/<slug>/_trimmed/`
  (`log.json` records the reason, timestamp and similarity), so a restore is exact — the
  original embedding is put back, not recomputed.
