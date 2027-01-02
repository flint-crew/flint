# Cublet imaging (experimental)

`flint_flow_beam_cublet_pipeline` cleans a beam island by island. It is an
experiment.

Give it one measurement set or several, ahead of the strategy file:

```bash
flint_flow_beam_cublet_pipeline beam00.ms beam01.ms cublet.yaml wsclean.sif cluster.yaml
```

Several are imaged at once, each on its own, and their tasks share the one
dask cluster. Nothing else is shared between them. If one fails the others
carry on to the end, and the flow then fails.

Every measurement set keeps its reordered visibilities in the `--work-dir`
while a round runs, so the space needed grows with the number given.

The reasoning behind it is in [Why cublet imaging works the way it does](cublet_design.md).

1. A wide MFS image with few channels is made and masked with
   [eye-patch](masking.md).
2. The mask is split into islands. Each gets a square window, its own clean
   mask, and a shift to its centre.
3. Each island is imaged on its own, in a small image with many channels, and
   its clean components are saved.
4. The new components of all islands are predicted with `crystalball` and
   subtracted from the data.
5. Steps 3 and 4 repeat, each round cleaning deeper.
6. With more than one cycle, steps 1 to 5 repeat on what is left of the data.
7. A final image of what is left is made, and all the components found are
   restored onto its MFS image.

Islands only meet in the visibilities, through the sidelobes they put on each
other. A round stops every island at the same level,
`peak * (1 - round_gain) ** round`, so the rounds are the major cycles.

The clean mask of an island keeps its components on real emission, so an island
can not mistake the sidelobe of another for a source. At worst the sidelobe is
taken into its own flux, which the next round corrects once the other island
has been subtracted. Rounds can therefore be deep. Stopping a round near the
far sidelobe level of the PSF, below the brightest island, is as deep as is
useful: the default `round_gain` of 0.97 with three rounds reaches 0.003% of
the brightest island. Bright islands are right after the first round, and
faint ones after the second.

An island is left out of a round when nothing above the level of the round is
left inside its mask. What is left is measured as an absolute value, so an
island that was cleaned too far counts as unfinished.

## Cycles

`--cycles` sets how many times the whole beam is imaged to find islands. A
later cycle images the data less the components found so far, and masks that
image. With the bright islands gone the mask reaches fainter emission.

The mask of a cycle is joined with the masks of the cycles before it, and the
islands are found again on the result. An island of an earlier cycle is
therefore never closed. It is imaged again whenever something is left inside
its mask, be it positive or negative, and it is one island with any new
emission that touches it.

Each island image starts from an empty model, so what a later cycle finds for
an island is a correction to its earlier components, and may be negative.

The first cycle has `--rounds` rounds and each later cycle `--later-rounds`,
which is 1 by default. Faint islands hardly put sidelobes on each other, so
more are seldom needed. The cycles stop early when one finds no islands, or
no components.

Set `--threshold-floor`, in Jy, when using cycles. An island with nothing
above it left inside its mask is not imaged, and without it every island of
every cycle is imaged in every round. It only stops the cleaning. Where
components may go is set by the masks alone.

## Strategy

Two operations are read from the strategy file: `cubletimage` for the MFS image
and its mask, and `cubletisland` for the island images. Both are keyed by
cycle, as `selfcal` is keyed by round. Each cycle is laid over `defaults` on
its own, so a later cycle repeats what it shares with an earlier one. A cycle
past the last one given uses the last.

```yaml
version: 0.2

defaults:
  wsclean:
    scale: 2.5asec
    weight: briggs 0.5

cubletimage:
  1:
    wsclean:
      size: 8144
      channels_out: 4
      fit_spectral_pol: 2
      multiscale: true
      multiscale_scales: [0, 8, 16, 32]
    masking:
      use_mac: true
      flood_fill: true
      beam_shape_erode: true
      seed_clip: 1.5
      multiscale_scales: [0, 8, 16, 32]
  2:
    wsclean:
      size: 8144
      channels_out: 4
      fit_spectral_pol: 2
      multiscale: true
      multiscale_scales: [0, 8, 16, 32]
    masking:
      use_mac: true
      flood_fill: true
      beam_shape_erode: true
      seed_clip: 1.2
      multiscale_scales: [0, 8, 16, 32]

cubletisland:
  1:
    wsclean:
      channels_out: 72
      fit_spectral_pol: 3
      gain: 0.7
      niter: 1000
      multiscale: true
      multiscale_scales: [0, 8, 16, 32]
      auto_mask: null
      auto_threshold: 0.75
      local_rms: false
```

Notes on the island options:

- The flow sets `size`, `shift`, `super_weight`, `threshold` and the mask of
  each island, and where its reordered visibilities go. A `temp_dir` given
  here is used for its images instead, as described below. `super_weight` is the padded island size
  over the padded MFS image size, which gives the island the weights of the MFS
  image. The default wsclean padding of 1.2 is assumed.
- `mgain` defaults to 1, as the rounds are the major cycles. Each island is then
  one pass for its PSF and one for its image. Set `mgain` to have wsclean run
  major cycles of its own within a round.
- `fit_spectral_pol` is needed, as wsclean saves components as polynomials.
- The clean mask is the island, so auto-masking is turned off.
- wsclean stops at the higher of `auto_threshold` and the level of the round,
  so the noise sets the depth once the rounds have gone below it.
- A robust mask allows a high `gain` with few iterations. That also keeps the
  component lists, and so their prediction, small.
- With a per-scale mask the `multiscale_scales` of the mask and of both wsclean
  blocks should match.
- The `size` and `scale` of the MFS image have to be the same in every cycle,
  as the masks of the cycles are joined pixel by pixel.

## Antenna screens

`--antenna-screens` corrects errors that differ across the beam. It is a first
sketch and has not been run on real data. By default it is off.

`--screen-model` sets what is solved for: `phase`, `amplitude` or `phase+amplitude`.
Each is a polynomial over the beam for each antenna, of `--screen-order`. Phases are
held for `--screen-interval` seconds. Amplitudes are held for the longer
`--screen-amplitude-interval`, and solved for after the phases within it. Both are
rounded to whole integrations. Once the
first cycle ends, and then in each round:

1. solves for the screens of all antennas at once, with every component found so far
2. subtracts the model, with the phases of the screens applied, from the data as first given

Each component has the phase of its own position, so the model has no facets and no
steps.

The islands of the next cycle are then imaged with the phase at their own centre
corrected, so `--cycles` has to be 2 or more for the screens to change what is
cleaned. This needs wsclean 3.5 or newer.

What to know before using it:

- A screen is the same for the whole band.
- `--screen-smearing` smears the model by the width of a channel and by the turn of
  the Earth in an integration, as the data are. It is off by default, and belongs off
  for components cleaned from the data: smearing stretches a source in the image, a
  deep clean puts that stretch into its components, and smearing them again counts it
  twice. In a simulation where no antenna pointed away, the wrong choice made the
  antennas on the longest baselines seem to point up to an arcminute away, whichever
  way it was wrong. A clean that is not deep leaves some smearing out of its
  components. To check real data, solve both ways and look at the antennas on the
  longest baselines.
- The solver starts from no error at all, and gets lost when the phases are about a
  radian or more. Starting from a complex gain for each antenna would help, and is
  yet to be done.
- An antenna without data, or whose solution does not settle, is NaN in the saved
  screens and left uncorrected. If many antennas do not settle, all are. The log says
  how many.
- Each interval is its own dask task. The whole model is predicted again for every
  step of the solver, which is most of the cost. Amplitudes about double it. The log
  says how many core hours to expect.
- An island is still imaged with the one phase, that at its centre.
- The images of the whole beam, and the restored cube, are not corrected.
- The gains can absorb flux that the model lacks. Keep the order low.

### Amplitudes

Amplitudes are solved for and saved, and never applied to the model or the images.
They are there to look for pointing errors: moving a Gaussian beam adds a slope to
its log amplitude, which is what a screen of order 1 holds.

```python
from flint.cublet.screens import AntennaScreens

screens = AntennaScreens.load(path)
offsets = screens.pointing_offsets()  # radians, (time, antenna, l and m)
```

This takes the beam to be a Gaussian. With a holography cube, the measured beams can be
used instead. This finds the one motion of each dish that gives the amplitudes of
every beam it is given:

```python
from flint.cublet.pointing import SolvedBeam, find_pointing

pointing = find_pointing(
    [
        SolvedBeam(screens, ms=ms, source_list=source_list),
        SolvedBeam(other_screens, ms=other_ms, source_list=other_source_list),
    ],
    holofile=holofile,
    solve_rotation=True,
)
pointing.offsets  # radians, (time, antenna, l and m)
pointing.rotation  # radians, (time, antenna), north through east
pointing.misfit  # what is left of the log amplitudes, (time, antenna)
```

`solve_rotation` also solves for the roll of the dish, and is off by default. To see
what the roll does, compare the `misfit` with and without it. It always drops a
little, as there is one more unknown. A roll mostly moves beams sideways, by more the
further they are from the middle, so it takes beams on opposite sides of the field to
tell it from an offset. A beam alone only shows it by its shape, and needs screens of
order 2. `pointing.rotation_signal` says how much a roll changes the log amplitudes
that an offset can not.

- `source_list` has to be the one the screens were solved with.
- The cube has to be of the same footprint and band. It is rotated as it is for linmos.
- The beam number is found from the measurement set, or set with `beam`.
- Components where the response is under `min_response`, 0.2 by default, are not used.
  A warning is given if they are bright enough to matter.
- All antennas are taken to have the beams of the cube, so a dish with a different beam
  looks like one that points away.
- A dish is NaN if it has no amplitudes in any one of the beams, or no motion within
  `max_offset_arcmin` gives them.

All motions are from the mean of the array. Before believing them:

- **The model has to be complete.** Missing flux does not look the same to every antenna.
  In a simulation with 90% of the flux in the model, offsets were wrong by half an
  arcminute or more, which no check here can see.
- **Solve single beams on their own and compare.** All beams of a dish share its
  pointing and each sees other sources, so what differs between them is not pointing.
- **Use `phase+amplitude`**, unless the phases are known to be good. Phase errors left in
  the data look like a loss of amplitude.

#### Adding a known error

`flint_misc_inject_pointing` tests whether an error of a known size can be found in
real data. It adds what three dishes that point 30 arcseconds away would change, solves
for the screens again, and logs how much of the error came back:

```bash
flint_misc_inject_pointing beam.ms <stem>.to-c1r1-sources.txt \
    <stem>.c1r1-screens.npz holography.fits --screen-amplitude-interval 600
```

- Give the source list with the same `c<cycle>r<round>` as the screens, and the same
  `--screen-` options as the flow was run with. The model and order are read from the
  screens.
- `--antennas`, `--offset-arcsec` and `--roll-deg` change the error.
- The data are not changed. Two columns are added to the measurement set, each as large
  as the data, so there has to be room for them. They can be deleted after.
- It solves as many intervals as the flow did, on one machine with `--max-workers`
  threads.

Close to 100% should come back, and the other antennas should hardly move. If not, look
for a warning on components under `min_response`, which are solved with but not used to
find the pointing. `--min-response` can be lowered to include them.

An error that comes back shows that the solver copes with the noise, flags and coverage
of the data. It does not show that the pointing found without it is right: in a
simulation with 80% of the flux in the model all of the error came back, while the
pointing itself was wrong by an arcminute. Only beams that agree can show that.

The screens are saved as `*.c<cycle>r<round>-screens.npz` in the `--work-dir`.

## A restored cube

Only the MFS image is restored by default. Give `--cube-channels N` to also
get a restored cube of the whole beam with `N` channels:

1. What is left is imaged in `N` channels without cleaning, each by a wsclean
   call of its own, so they run in parallel. The channels of the data are split
   as evenly as `-channels-out` would.
2. Every channel image has all components added to it, also in a task of its
   own. A component is evaluated over the frequencies of its channel, and
   restored with the beam of that channel. The images wsclean made of the
   channel are then deleted.
3. The restored channels are joined into one cube with fitscube, and deleted.

The channels are imaged with the options of the MFS image, as one channel
each. The channel beams are not made the same. A channel with no data has no
beam, and goes into the cube as it is.

Each call reorders its channels into a folder of its own in the `--work-dir`,
or below the `temp_dir` of the MFS image if one is given.

### The weights of the cube are not those of the islands

The islands are imaged with `join_channels`, so wsclean works out one set of
weights from the whole band and gives it to every channel. A channel of the
cube is imaged by a call that only sees its own channels, so it is weighted
from those alone. wsclean has no option to give separate calls the weights of
the whole band.

What this means:

- The components are not affected. They are a model of the sky and do not
  depend on the weights.
- The beam of a cube channel differs from the beam the islands had at that
  frequency. With a Briggs weighting a single channel is weighted closer to
  natural than the same channel within the joined band, so expect a somewhat
  wider beam and a different noise.
- What is left in a cube channel was not cleaned against the PSF it is now
  imaged with. This only matters for emission that was not cleaned.

Imaging all channels in one joined call would give the island weights, but it
makes the channels one after another and takes far longer.

## Leaving out large islands

`--max-size` ignores every island whose image would be larger than that many
pixels a side. By default none are ignored. An ignored island is not cleaned
and nothing of it is subtracted, so it stays in the image of what is left. The
log names how many were ignored, and their sizes.

It is meant for testing. A large island with many channels needs far more
memory than a small one, and one that a worker can not hold fails the run.

## Imaging nearby islands together

Every wsclean call has a cost that does not depend on the size of its image, so
many small images are slow. `--patch-area` has nearby islands share one image,
called a patch. By default every island is imaged alone.

Pairs of islands are taken closest first. Their patches are joined when the
image of the two together:

- has fewer than `--patch-area` pixels more than their two images, and
- is no wider than `--patch-max-size` pixels, 1024 by default.

The first keeps a patch from taking in empty sky, and the second keeps it
inside the memory of a worker. A larger `--patch-area` gives fewer and larger
images. `65536`, the pixels of a 256 pixel image, is a place to start. It is a
quick pass, and not the best grouping there is.

An island is cleaned in one patch only. The image of a patch is as wide as its
islands, with the padding of `--pad-factor` for the largest of them, so an
island alone has the image it had before. `--max-islands` and `--max-size` then
count and measure patches.

The image of one patch can still hold part of an island of another, which is
masked and so not cleaned there. The log of each cycle says how many do. The
same happens without patches, and more often.

To see what was imaged, each cycle writes `cublet/cycle<N>/masks/*.patches.fits`.
It is an image of the beam where the islands of a patch and the outline of its
image have the number of the patch, and all else is 0.

## Where an island writes its images

An island writes its images to a directory of its own, and only the MFS images
and the component list are then moved beside the measurement set. The channel
images are deleted first. With many islands this matters: a shared file system
slows to a crawl when hundreds of tasks create and delete files in one
directory.

By default that directory is inside the `--work-dir`. Give a `temp_dir` under
`cubletisland` to put it on storage local to the node, such as a ramdisk:

```yaml
cubletisland:
  1:
    wsclean:
      temp_dir: $MEMDIR/$FLINT_UUID
```

Environment variables are read on the worker, and `$FLINT_UUID` becomes a
random name. The flow adds a folder for the island below it and removes that
folder when the island is done. The reordered visibilities are not written
there, as the islands of a round share them. If a variable is not set the
default directory is used.

A ramdisk counts towards the memory of the job. The images of a small island
are a few MB a channel, but a large island with many channels can take several
GB before its channel images are deleted.

## Reordered visibilities

By default the first island of a round reorders
the visibilities, and the other islands of the round share its files. This
needs a `--work-dir` that every worker can see. Do not point it at node-local
storage. With `--no-reuse-reordered` every island reorders for itself, which
an older wsclean without the reorder options needs.

The island masks are kept in the `--work-dir` too, so it also has to be bound
into the wsclean container. The default, a `cublet` folder beside the
measurement set, already is.

With several measurement sets each has a folder of its own inside the
`--work-dir`, named for the measurement set.

## Predicting

`crystalball` splits its work into chunks of rows and of components, and only
chunks can be spread over workers. Left to itself it tends to put a whole beam
in one chunk, which a single worker then predicts. `--row-chunks` and
`--model-chunks` set the sizes, and have to be given together.

## Stalls

With `--watch-cluster` the flow logs once a minute what the dask scheduler holds:
the state of its tasks, those yet to start, what each worker is running and
when it was last heard from, and where each running task is in its code.

The dask scheduler runs inside the flow, beside the threads that submit tasks.
With many measurement sets it can fall so far behind them, when thousands of
islands are submitted at once, that dask drops its connection after 30 seconds
and the flow hangs. `--submit-pause 0.03` has one island submitted at a time
across all the measurement sets, with that many seconds between them, which
lets the scheduler keep up. Submitting then takes about twice as long. Without
it nothing is paced.

## Outputs

- Timestamped copies of the strategy file, and of the options the run was
  given (`beam_cublet_options-<time>.yaml` and
  `cublet_crystalball_options-<time>.yaml`), beside the measurement set.
  Measurement sets in the same folder share one copy.
- The component list of each island, named with a `c<cycle>r<round>i<island>`
  suffix, beside the measurement set. An island keeps its number only within a
  cycle. The FITS images of an island are deleted once it has been imaged. Give
  `--keep-island-images` to keep them, named the same way.
- The MFS image of each cycle. Those of later cycles have a `cycle<N>` suffix.
- With several measurement sets, the `cublet` paths below are
  `cublet/<measurement set>`.
- `cublet/cycle<N>/masks`, the clean masks of each island and
  `*.patches.fits`, an image of what each wsclean call covered, and
  `cublet/cycle<N>`, the joined mask of the cycle.
- `cublet/*.c<cycle>r<round>-sources.txt`, the components found in that round,
  and `cublet/*.to-c<cycle>r<round>-sources.txt`, all components up to it.
- The `--residual-column` of the measurement set, or the column with an `_ALT`
  suffix. Subtractions alternate between the two, so that a rerun of one can
  not subtract twice. The log of the last subtraction names the column.
- With `--cube-channels`, the restored cube, with the `cubletrestoredchan`
  suffix. The channel images of what is left are not kept.
- An image of what is left, with the `cubletresidual` suffix. Nothing is
  cleaned in it, so the flow sets `make_psf` for wsclean to fit a beam. An MFS
  image in the strategy with a `niter` of 0 needs `make_psf: true` as well, and
  with a `channels_out` of 1 also `join_channels: false`.
- The MFS image of what is left with every component found restored onto it,
  with the `cubletrestored` suffix. wsclean does this with `-restore-list`,
  using the beam recorded in the image. It is not corrected for the primary
  beam.
