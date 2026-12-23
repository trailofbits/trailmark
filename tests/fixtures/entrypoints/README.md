# Entrypoint study

Trailmark matched **428 of 436 handler checks** and **121 of 127 registration
checks** on the original 371 source selections. All 182 controls were present
and untagged. Seven of the eight missed handlers resolve when the selection
includes the missing modules or declarations. The [wider selections](context.json)
are scored separately.

These [reviewed cases](projects.json) describe how specific projects use
their frameworks. They cannot predict coverage for a new application.
The study led to additional matches in 24 of 47 frontends. The follow-up
added 18 matches in nine frontends and retained every previously correct
label and registration.

| Source tree | Declarations tagged | Correct or unspecified kind | Resolved sites |
| --- | ---: | ---: | ---: |
| Git commit `16f94d9f` | 170/436 | 167/436 | 7/127 |
| Before sampling, including uncommitted work | 290/436 | 290/436 | 49/127 |
| After the first round of fixes | 410/436 | 410/436 | 106/127 |
| After follow-up, original selections | 428/436 | 428/436 | 121/127 |

The tables below compare the second and fourth rows. The first row gives
a reproducible reference for the entire change. The three kind changes
involve Erlang OTP messages, which now carry `third_party` instead of
the generic exported API classification.

## What developers actually used

- Applications frequently register a handler away from its declaration.
  UTM passes an existing method to [a SwiftUI URL modifier](https://github.com/utmapp/UTM/blob/3d4b8d8cb1ce93a8b1a9610695c12487685f0c15/Platform/Shared/ContentView.swift#L61).
  Swift Package Index groups [Vapor registrations](https://github.com/SwiftPackageIndex/SwiftPackageIndex-Server/blob/28b2dde48bff10d4b3658148427b194887c7d0a4/Sources/App/routes.swift#L39)
  in separate `do` blocks. Binding a callback requires both its source
  position and evidence about its owner or router.
- Project layout matters. The same [AWX view](https://github.com/ansible/awx/blob/007e21f7c044206716b88dc561dda0871a604a71/awx/api/views/root.py#L55)
  now resolves both at the repository root and under `awx/api`. The latter
  works because the selected root supplies the missing prefix of the
  absolute import. Matching the filename alone would risk selecting an
  unrelated view.
- Multiple conventions can identify one declaration. Datasette's
  [Click group](https://github.com/simonw/datasette/blob/1b5acfa5a98d67649432aedd8207d874181484af/datasette/cli.py#L129)
  is also a script target. The two root choices for AWX and two checks
  for Datasette account for the repeated labels. Grouping by repository,
  path, line and name gives 434 distinct positive declarations. At least one
  selection matched for 289 before and 426 after. Both repeated checks
  now pass in every selection.
- Source syntax matters even when the entrypoint convention is clear.
  Aiken validator comments, Cairo component aliases and a detached final
  Lean declaration could hide the handler. Bounded parser retries preserve
  the original diagnostics. See [parser coverage](../../../docs/parser-coverage.md).
- Dispatch often depends on the shape of an argument. A Cobra command
  can receive a callback returned by a factory. A Fastify plugin can pass
  an imported object with an inline handler. Laravel and Mojolicious
  applications can name their controllers with strings. In these cases
  the detector needs to identify the callable behind the registration.

## When the selection changes the answer

We used the same revisions, declarations and registration labels to
[replay seven selections](context.json) with more context. The replay
includes one additional control for the Kotlin builder. It covers 10
positive checks, eight sites and 10 controls. Nine handlers and seven
sites resolve, and all controls remain untagged.

| Project | Additional context | Handler checks before → after | Site checks before → after |
| --- | --- | ---: | ---: |
| [Woodpecker](https://github.com/woodpecker-ci/woodpecker/blob/71b185290f1105bf2bad2e555a07afd1280bfdd7/server/api/z.go#L37) | Root containing the Go module manifest | 0 → 1 | 0 → 1 |
| [Podman](https://github.com/podman-container-tools/podman/blob/50a4166e234ca1ad0761cbf13f62a1e463cbd815/pkg/api/handlers/libpod/info.go#L14) | Go module root and middleware implementation | 0 → 1 | 0 → 1 |
| [Linkora](https://github.com/LinkoraApp/sync-server/blob/64c1919e5fdae2489346b216e1c9b70a368afb86/src/main/kotlin/com/sakethh/linkora/presentation/routing/http/TagsRouting.kt#L14) | Imported Ktor builder with a typed receiver block | 0 → 2 | 0 → 2 |
| [NetBox](https://github.com/netbox-community/netbox/blob/115d1512188070d5ef488509b4206d4b930a0fc8/netbox/core/api/views.py#L50) | Package initializer and six modules behind a wildcard import | 1 → 3 | 1 → 1 |
| [Meilisearch](https://github.com/meilisearch/meilisearch/blob/0c7f8f472f1ab978256a83c4825899bd53cba075/crates/meilisearch/src/routes/render.rs#L98) | Actix adapter and its forwarding implementation | 0 → 1 | 0 → 1 |
| [Joplin](https://github.com/laurent22/joplin/blob/71ab522f76579dcecad10b80cfec904d37e1e014/packages/server/src/routes/api/ping.ts#L9) | Custom router implementation and route types | 1 → 1 | 1 → 1 |
| [NodeBB](https://github.com/NodeBB/NodeBB/blob/e3bc4cefe47a0c40d0f7847ac8ef2e19c43b0eaa/src/routes/meta.js#L5) | Router setup and controller exports | 0 → 0 | 0 → 0 |

Replacing these seven selections in the original totals gives **435/436**
positive checks and **126/127** registrations. This comparison counts
each original check once. The new results reflect what Trailmark could
infer with the additional files, which can include parser diagnostics.

Joplin already matched the custom router convention. NodeBB remains a
candidate. Its router receives the app and controllers through parameters,
and [the wrapper](https://github.com/NodeBB/NodeBB/blob/e3bc4cefe47a0c40d0f7847ac8ef2e19c43b0eaa/src/routes/helpers.js#L81)
can return the controller or an async function that calls it. Trailmark
reports unresolved receiver, handler and wrapper bindings.

## How we sampled and scored

On December 22, 2026 we searched GitHub for public projects by topic,
language and framework,
ordered topic searches by stars and supplemented them with known projects
and targeted searches for less common conventions. We inspected shallow
source checkouts and excluded private, archived and forked repositories.
We selected actual use sites by reading source, including library drivers,
launchers, server modules and schema files. The WhyML executable supplement
is an extraction benchmark. We did not install or run the sampled applications.

The sample contains 335 repositories, 396 source files, 40 configuration
files and 109 framework or language convention labels. Every frontend has
at least three repositories.
At collection, 214 repositories had at least 1,000 stars, 120 had at least
10,000 and 65 had fewer than 100. The median was 4,114. Smaller projects
helped cover less common languages and older frameworks. Popularity and
purposeful selection both bias the sample. A framework label can cover just
one usage pattern. For example, the clap checks cover binary startup, the
Next.js checks cover App Router exports and the VB.NET checks cover Main.
There are no dedicated checks here for kernel IOCTL or syscall handlers,
standalone PHP superglobal reads, framework-generated startup, or every
combination of framework version and language.

We separated the initial projects into study and validation partitions
before probing their labels. We used seed 991 for grouped draws, favored groups of at least
three projects and kept a repository in the same partition across groups.
Both partitions contain all 47 frontends. The initial comparison on 95 reserved
projects yielded 84/124 before and 107/124 after. The scorer missed a second
Tact receiver in both runs because the parser suffixes overloaded names.
Matching the role and line adds one hit to each side. We then investigated
misses, added targeted cases and refined detectors. The final validation
row includes those follow-ups and is no longer a blind estimate.
The `dynamic_extra`, `dynamic_followup`, `native_extra`, `spring_extra`,
`extra_b` and `executable_extra` groups identify supplemental selections.
Use the pinned partition field to reproduce the split.

A positive check requires a tag on the expected source declaration.
The scorer records kind mismatches separately. There were none among
the matches. Five checks accept any entrypoint kind. A tag may come from
another applicable convention, such as a console script manifest.
A site check requires resolved evidence for that same node at the reviewed
path and line, excluding generic callable references and declaration-only
rules. A site match does not establish runtime activation.

All 182 negative checks pass. Two Julia compatibility helpers under
`@static if` were absent in the first round. Trailmark now retains both
definitions without choosing which branch executes.
In 60 selections marked `complete`, we also checked for tags outside the
reviewed set. All 36 baseline tags and 44 revised tags in these selections
matched a positive label. Twenty-one selections had only negative checks.
The other selections have partial labels, so the study cannot measure
overall precision. Specification-only frontends test restraint. They
contribute no positive runtime denominator.

## Results by partition

| Partition | Projects | Tagged before | Tagged after | Sites before | Sites after | Controls | Diagnostics |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Study | 232 | 197/298 | 291/298 | 36/90 | 85/90 | 127/127 | 33/252 |
| Validation | 103 | 93/138 | 137/138 | 13/37 | 36/37 | 55/55 | 19/119 |
| Combined | 335 | 290/436 | 428/436 | 49/127 | 121/127 | 182/182 | 52/371 |

## By language

A dash means there was no check of that kind. The controls column shows how
many expected non-entrypoints Trailmark parsed and left untagged. Diagnostics
count components with at least one diagnostic in the final run. A diagnostic
can affect a different declaration in the same file.

| Frontend | Projects | Tagged before | Tagged after | Sites before | Sites after | Controls | Diagnostics |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| aiken | 3 | 1/5 | 5/5 | — | — | — | 2/3 |
| bash | 3 | 3/3 | 3/3 | — | — | 1/1 | 1/3 |
| c | 6 | 3/7 | 7/7 | 0/4 | 4/4 | 4/4 | 4/6 |
| c_sharp | 9 | 9/11 | 11/11 | 2/3 | 3/3 | 4/4 | 0/9 |
| cairo | 3 | 1/3 | 3/3 | — | — | — | 3/3 |
| circom | 3 | 3/3 | 3/3 | — | — | — | 0/3 |
| cpp | 3 | 3/6 | 6/6 | 0/3 | 3/3 | 3/3 | 5/6 |
| dafny | 3 | 1/1 | 1/1 | — | — | 4/4 | 0/4 |
| dart | 6 | 7/7 | 7/7 | — | — | — | 0/6 |
| erlang | 6 | 7/7 | 7/7 | — | — | — | 0/6 |
| fstar | 3 | 1/1 | 1/1 | — | — | 4/4 | 1/4 |
| func | 3 | 5/5 | 5/5 | — | — | — | 0/3 |
| go | 24 | 9/28 | 26/28 | 8/24 | 22/24 | 25/25 | 0/24 |
| graphql | 3 | 4/4 | 4/4 | — | — | — | 0/3 |
| haskell | 10 | 5/11 | 11/11 | — | — | — | 0/10 |
| java | 26 | 33/36 | 36/36 | — | — | 10/10 | 0/27 |
| javascript | 6 | 3/8 | 7/8 | 3/6 | 5/6 | 3/3 | 0/6 |
| julia | 3 | 0/3 | 3/3 | 0/3 | 3/3 | 5/5 | 3/4 |
| kotlin | 10 | 8/14 | 12/14 | 0/6 | 4/6 | 4/4 | 0/10 |
| lean | 3 | 1/3 | 3/3 | — | — | — | 2/3 |
| lua | 3 | 2/4 | 4/4 | — | — | — | 0/3 |
| masm | 4 | 4/4 | 4/4 | — | — | — | 3/4 |
| move | 3 | 3/3 | 3/3 | — | — | — | 1/3 |
| objc | 3 | 0/5 | 5/5 | — | — | — | 2/3 |
| perl | 13 | 14/19 | 19/19 | 0/2 | 2/2 | 5/5 | 0/16 |
| php | 12 | 11/13 | 13/13 | 5/7 | 7/7 | 8/8 | 0/12 |
| powershell | 3 | 3/3 | 3/3 | — | — | — | 1/3 |
| proto | 3 | 7/7 | 7/7 | — | — | — | 0/3 |
| proverif | 3 | — | — | — | — | 3/3 | 1/3 |
| python | 33 | 41/57 | 55/57 | 9/11 | 11/11 | 35/35 | 4/45 |
| r | 9 | 9/12 | 12/12 | 6/9 | 9/9 | 1/1 | 0/10 |
| rego | 3 | 2/3 | 3/3 | — | — | — | 1/3 |
| rocq | 3 | — | — | — | — | 3/3 | 3/3 |
| ruby | 11 | 16/20 | 20/20 | — | — | 8/8 | 0/17 |
| rust | 15 | 10/20 | 19/20 | 0/10 | 9/10 | 13/13 | 0/15 |
| solidity | 3 | 4/4 | 4/4 | — | — | 1/1 | 0/3 |
| sql | 3 | 5/5 | 5/5 | — | — | — | 3/3 |
| sway | 3 | 2/3 | 3/3 | — | — | — | 0/3 |
| swift | 13 | 5/25 | 25/25 | 0/12 | 12/12 | 5/5 | 2/15 |
| tact | 4 | 7/7 | 7/7 | — | — | — | 1/4 |
| tamarin | 3 | — | — | — | — | 3/3 | 1/3 |
| thrift | 3 | 6/6 | 6/6 | — | — | — | 0/3 |
| tlaplus | 3 | — | — | — | — | 3/3 | 0/3 |
| typescript | 35 | 24/42 | 42/42 | 16/27 | 27/27 | 21/21 | 1/37 |
| vb | 3 | 3/3 | 3/3 | — | — | 2/2 | 3/3 |
| whyml | 3 | 1/1 | 1/1 | — | — | 4/4 | 4/4 |
| zig | 4 | 4/4 | 4/4 | — | — | — | 0/4 |

## By framework or convention

Rows separate languages even when they share a framework. Each example
identifies one of the checked repositories. The manifest records the source
file, declaration line, use case and any reviewed registration for each check.
A project may appear in several rows.

| Language and convention | Projects | Tagged before | Tagged after | Sites before | Sites after | Controls | Diagnostics | Example |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| aiken / Aiken | 3 | 1/5 | 5/5 | — | — | — | 2/3 | Anastasia-Labs/aiken-design-patterns |
| bash / Bash | 3 | 3/3 | 3/3 | — | — | 1/1 | 1/3 | nvm-sh/nvm |
| c / C | 3 | 3/3 | 3/3 | — | — | 1/1 | 3/3 | redis/redis |
| c / libuv | 3 | 0/4 | 4/4 | 0/4 | 4/4 | 3/3 | 1/3 | neovim/neovim |
| c_sharp / ASP.NET Core | 3 | 3/4 | 4/4 | — | — | — | 0/3 | jellyfin/jellyfin |
| c_sharp / ASP.NET Core Minimal APIs | 3 | 2/3 | 3/3 | 2/3 | 3/3 | 3/3 | 0/3 | duplicati/duplicati |
| c_sharp / Azure Functions | 3 | 4/4 | 4/4 | — | — | 1/1 | 0/3 | imgbot/Imgbot |
| cairo / Starknet | 3 | 1/3 | 3/3 | — | — | — | 3/3 | OpenZeppelin/cairo-contracts |
| circom / Circom | 3 | 3/3 | 3/3 | — | — | — | 0/3 | selfxyz/self |
| cpp / Qt | 3 | 3/6 | 6/6 | 0/3 | 3/3 | 3/3 | 5/6 | obsproject/obs-studio |
| dafny / Dafny | 3 | 1/1 | 1/1 | — | — | 4/4 | 0/4 | Consensys-Incorporated/evm-dafny |
| dart / Dart Frog | 3 | 3/3 | 3/3 | — | — | — | 0/3 | RafaelBarbosatec/bonfire_multiplayer |
| dart / Flutter | 3 | 4/4 | 4/4 | — | — | — | 0/3 | localsend/localsend |
| erlang / Cowboy | 3 | 4/4 | 4/4 | — | — | — | 0/3 | vernemq/vernemq |
| erlang / gen_server | 3 | 3/3 | 3/3 | — | — | — | 0/3 | emqx/emqx |
| fstar / F\* | 3 | 1/1 | 1/1 | — | — | 4/4 | 1/4 | FStarLang/steel |
| func / FunC | 3 | 5/5 | 5/5 | — | — | — | 0/3 | ton-blockchain/ton |
| go / Chi | 3 | 1/3 | 3/3 | 1/3 | 3/3 | 3/3 | 0/3 | juanfont/headscale |
| go / Cobra | 3 | 0/3 | 3/3 | 0/3 | 3/3 | 5/5 | 0/3 | nektos/act |
| go / Echo | 3 | 4/6 | 6/6 | 3/5 | 5/5 | 2/2 | 0/3 | Ehco1996/ehco |
| go / Fiber | 3 | 1/3 | 3/3 | 1/3 | 3/3 | 3/3 | 0/3 | JioTV-Go/jiotv_go |
| go / Gin | 3 | 0/4 | 3/4 | 0/4 | 3/4 | 3/3 | 0/3 | AlistGo/alist |
| go / Gorilla mux | 3 | 1/3 | 2/3 | 1/3 | 2/3 | 3/3 | 0/3 | portainer/portainer |
| go / gRPC | 3 | 0/3 | 3/3 | — | — | 3/3 | 0/3 | temporalio/temporal |
| go / net/http | 3 | 2/3 | 3/3 | 2/3 | 3/3 | 3/3 | 0/3 | usememos/memos |
| graphql / GraphQL | 3 | 4/4 | 4/4 | — | — | — | 0/3 | saleor/saleor |
| haskell / Haskell | 3 | 3/3 | 3/3 | — | — | — | 0/3 | jgm/pandoc |
| haskell / Servant | 3 | 0/4 | 4/4 | — | — | — | 0/3 | wireapp/wire-server |
| haskell / Yesod | 4 | 2/4 | 4/4 | — | — | — | 0/4 | purescript/pursuit |
| java / Android | 3 | 4/4 | 4/4 | — | — | 1/1 | 0/3 | termux/termux-app |
| java / JAX-RS | 3 | 5/5 | 5/5 | — | — | 2/2 | 0/3 | keycloak/keycloak |
| java / Servlet | 3 | 4/4 | 4/4 | — | — | 2/2 | 0/3 | apache/tomcat |
| java / Spring GraphQL | 3 | 4/4 | 4/4 | — | — | 1/1 | 0/3 | HBTGmbH/salat |
| java / Spring JMS | 3 | 4/4 | 4/4 | — | — | 2/2 | 0/3 | galeb/galeb |
| java / Spring Kafka | 3 | 4/4 | 4/4 | — | — | 1/1 | 0/3 | metersphere/metersphere |
| java / Spring MVC | 3 | 4/4 | 4/4 | — | — | — | 0/3 | alibaba/nacos |
| java / Spring RabbitMQ | 3 | 2/4 | 4/4 | — | — | — | 0/3 | macrozheng/mall |
| java / Spring SQS | 3 | 2/3 | 3/3 | — | — | 1/1 | 0/3 | thomasdacosta/bff-marvel-api |
| javascript / Cloudflare Workers | 1 | 0/2 | 2/2 | — | — | — | 0/1 | maillab/cloud-mail |
| javascript / Express | 3 | 2/4 | 3/4 | 2/4 | 3/4 | 3/3 | 0/3 | louislam/uptime-kuma |
| javascript / Koa | 1 | 1/1 | 1/1 | 1/1 | 1/1 | — | 0/1 | forwardemail/forwardemail.net |
| javascript / Node HTTP | 1 | 0/1 | 1/1 | 0/1 | 1/1 | — | 0/1 | http-party/http-server |
| julia / HTTP.jl | 3 | 0/3 | 3/3 | 0/3 | 3/3 | 3/3 | 2/3 | GenieFramework/Genie.jl |
| julia / Julia | 1 | — | — | — | — | 2/2 | 1/1 | JuliaPluto/Pluto.jl |
| kotlin / Android | 3 | 4/4 | 4/4 | — | — | 1/1 | 0/3 | breezy-weather/breezy-weather |
| kotlin / Ktor | 4 | 0/6 | 4/6 | 0/6 | 4/6 | 3/3 | 0/4 | JetBrains/kotlinconf-app |
| kotlin / Spring MVC | 3 | 4/4 | 4/4 | — | — | — | 0/3 | spinnaker/spinnaker |
| lean / Lean | 3 | 1/3 | 3/3 | — | — | — | 2/3 | leanprover/lean4 |
| lua / LÖVE | 3 | 2/4 | 4/4 | — | — | — | 0/3 | a327ex/SNKRX |
| masm / Miden | 4 | 4/4 | 4/4 | — | — | — | 3/4 | 0xMiden/miden-vm |
| move / Move | 3 | 3/3 | 3/3 | — | — | — | 1/3 | MystenLabs/sui |
| objc / AppKit | 3 | 0/5 | 5/5 | — | — | — | 2/3 | sparkle-project/Sparkle |
| perl / Dancer | 3 | 3/3 | 3/3 | — | — | 2/2 | 0/3 | sukria/Broadway |
| perl / Dancer2 | 4 | 5/7 | 7/7 | 0/1 | 1/1 | 1/1 | 0/4 | PerlDancer/perldancer-website |
| perl / Mojolicious | 3 | 0/3 | 3/3 | 0/1 | 1/1 | — | 0/3 | Difegue/LANraragi |
| perl / Mojolicious::Lite | 3 | 3/3 | 3/3 | — | — | 2/2 | 0/3 | ovntatar/MicroCMS |
| perl / Perl CLI | 3 | 3/3 | 3/3 | — | — | — | 0/3 | Difegue/LANraragi |
| php / Laravel | 3 | 3/4 | 4/4 | 3/4 | 4/4 | 2/2 | 0/3 | firefly-iii/firefly-iii |
| php / PHP CLI | 3 | 3/3 | 3/3 | — | — | 2/2 | 0/3 | php/php-src |
| php / Symfony | 3 | 3/3 | 3/3 | — | — | 3/3 | 0/3 | wallabag/wallabag |
| php / WordPress | 3 | 2/3 | 3/3 | 2/3 | 3/3 | 1/1 | 0/3 | woocommerce/woocommerce |
| powershell / PowerShell | 3 | 3/3 | 3/3 | — | — | — | 1/3 | ChrisTitusTech/winutil |
| proto / gRPC | 3 | 7/7 | 7/7 | — | — | — | 0/3 | etcd-io/etcd |
| proverif / ProVerif | 3 | — | — | — | — | 3/3 | 1/3 | miculan/telegram-mtproto2-verification |
| python / aiohttp | 3 | 2/4 | 4/4 | 1/2 | 2/2 | 3/3 | 0/3 | Comfy-Org/ComfyUI |
| python / AWS Lambda | 3 | 3/3 | 3/3 | — | — | 1/1 | 0/3 | aws-solutions/instance-scheduler-on-aws |
| python / Celery | 3 | 3/3 | 3/3 | — | — | 1/1 | 0/3 | apache/superset |
| python / Click | 3 | 4/4 | 4/4 | — | — | 3/3 | 0/3 | psf/black |
| python / Django | 3 | 3/3 | 3/3 | 1/1 | 1/1 | 3/3 | 0/3 | paperless-ngx/paperless-ngx |
| python / Django REST Framework | 7 | 1/13 | 11/13 | 1/1 | 1/1 | 10/10 | 0/9 | paperless-ngx/paperless-ngx |
| python / FastAPI | 3 | 4/4 | 4/4 | — | — | 2/2 | 2/3 | open-webui/open-webui |
| python / Flask | 3 | 4/4 | 4/4 | — | — | 2/2 | 0/3 | apache/superset |
| python / gRPC | 3 | 2/4 | 4/4 | — | — | 2/2 | 0/3 | ray-project/ray |
| python / Pyramid | 3 | 3/3 | 3/3 | — | — | 3/3 | 0/3 | pypi/warehouse |
| python / Script guard | 3 | 3/3 | 3/3 | 2/3 | 3/3 | — | 0/3 | psf/black |
| python / Starlette | 3 | 4/4 | 4/4 | 4/4 | 4/4 | 3/3 | 0/3 | PrefectHQ/fastmcp |
| python / Typer | 3 | 5/5 | 5/5 | — | — | 2/2 | 2/3 | open-webui/open-webui |
| r / Plumber | 3 | 5/5 | 5/5 | 5/5 | 5/5 | 1/1 | 0/3 | praktiskt/nlg-markovify-api |
| r / Rscript | 3 | 3/3 | 3/3 | — | — | — | 0/3 | abreschi/Rscripts |
| r / Shiny | 4 | 1/4 | 4/4 | 1/4 | 4/4 | — | 0/4 | dreamRs/esquisse |
| rego / Rego | 3 | 2/3 | 3/3 | — | — | — | 1/3 | open-policy-agent/regal |
| rocq / Rocq | 3 | — | — | — | — | 3/3 | 3/3 | AbsInt/CompCert |
| ruby / Active Job | 3 | 3/3 | 3/3 | — | — | 1/1 | 0/3 | chatwoot/chatwoot |
| ruby / Rack | 3 | 3/3 | 3/3 | — | — | 3/3 | 0/3 | mastodon/mastodon |
| ruby / Rails | 3 | 3/3 | 3/3 | — | — | 1/1 | 0/3 | mastodon/mastodon |
| ruby / Sidekiq | 3 | 3/3 | 3/3 | — | — | 1/1 | 0/3 | mastodon/mastodon |
| ruby / Sinatra | 5 | 4/8 | 8/8 | — | — | 2/2 | 0/5 | gollum/gollum |
| rust / actix-web | 3 | 2/5 | 4/5 | 0/3 | 2/3 | 3/3 | 0/3 | meilisearch/meilisearch |
| rust / axum | 3 | 0/4 | 4/4 | 0/4 | 4/4 | 3/3 | 0/3 | atuinsh/atuin |
| rust / clap | 3 | 3/3 | 3/3 | — | — | 3/3 | 0/3 | sharkdp/fd |
| rust / Rocket | 3 | 5/5 | 5/5 | — | — | 1/1 | 0/3 | dani-garcia/vaultwarden |
| rust / warp | 3 | 0/3 | 3/3 | 0/3 | 3/3 | 3/3 | 0/3 | quickwit-oss/quickwit |
| solidity / Solidity | 3 | 4/4 | 4/4 | — | — | 1/1 | 0/3 | OpenZeppelin/openzeppelin-contracts |
| sql / PostgreSQL | 3 | 5/5 | 5/5 | — | — | — | 3/3 | grafana/grafana |
| sway / Sway | 3 | 2/3 | 3/3 | — | — | — | 0/3 | FuelLabs/sway-applications |
| swift / AppKit | 3 | 0/4 | 4/4 | — | — | 1/1 | 1/3 | iina/iina |
| swift / SwiftUI | 5 | 0/5 | 5/5 | 0/5 | 5/5 | 1/1 | 1/5 | utmapp/UTM |
| swift / UIKit | 3 | 5/9 | 9/9 | — | — | — | 0/3 | signalapp/Signal-iOS |
| swift / Vapor | 4 | 0/7 | 7/7 | 0/7 | 7/7 | 3/3 | 0/4 | SwiftPackageIndex/SwiftPackageIndex-Server |
| tact / Tact | 4 | 7/7 | 7/7 | — | — | — | 1/4 | tact-lang/tact |
| tamarin / Tamarin | 3 | — | — | — | — | 3/3 | 1/3 | tamarin-prover/tamarin-prover |
| thrift / Thrift | 3 | 6/6 | 6/6 | — | — | — | 0/3 | apache/hive |
| tlaplus / TLA+ | 3 | — | — | — | — | 3/3 | 0/3 | tlaplus/Examples |
| typescript / AWS Lambda | 3 | 3/3 | 3/3 | — | — | 3/3 | 0/3 | aws-solutions/dynamic-image-transformation-for-amazon-cloudfront |
| typescript / Bun | 3 | 2/3 | 3/3 | 2/3 | 3/3 | 2/2 | 0/3 | anomalyco/opencode |
| typescript / Cloudflare Workers | 2 | 0/2 | 2/2 | — | — | 2/2 | 0/2 | cloudflare/moltworker |
| typescript / Deno | 3 | 2/3 | 3/3 | 2/3 | 3/3 | 2/2 | 1/3 | InsForge/InsForge |
| typescript / Elysia | 4 | 5/5 | 5/5 | 5/5 | 5/5 | 2/2 | 0/4 | C4illin/ConvertX |
| typescript / Fastify | 3 | 1/3 | 3/3 | 1/3 | 3/3 | 3/3 | 0/3 | misskey-dev/misskey |
| typescript / Hono | 4 | 3/5 | 5/5 | 3/5 | 5/5 | 1/1 | 0/4 | anomalyco/opencode |
| typescript / Koa | 2 | 3/4 | 4/4 | 3/4 | 4/4 | 1/1 | 0/3 | laurent22/joplin |
| typescript / NestJS | 3 | 4/4 | 4/4 | — | — | 3/3 | 0/3 | immich-app/immich |
| typescript / Next.js | 3 | 1/3 | 3/3 | 0/2 | 2/2 | — | 0/3 | calcom/cal.diy |
| typescript / Node HTTP | 2 | 0/2 | 2/2 | 0/2 | 2/2 | 2/2 | 0/2 | openbot-hub/openbot |
| typescript / SvelteKit | 4 | 0/5 | 5/5 | — | — | — | 0/4 | huggingface/chat-ui |
| vb / VB.NET Main | 3 | 3/3 | 3/3 | — | — | 2/2 | 3/3 | staxrip/staxrip |
| whyml / WhyML | 3 | 1/1 | 1/1 | — | — | 4/4 | 4/4 | AdaCore/why3 |
| zig / Zig | 4 | 4/4 | 4/4 | — | — | — | 0/4 | ghostty-org/ghostty |

## Reproduce the comparison

Use the repository's development environment and Git with `--no-lazy-fetch`
support. The evaluator works offline. It expects a directory of clean
`owner__repository` Git checkouts. Each must have the recorded HEAD,
selected files and any listed configuration. Keep the workspace outside
other projects so parent configuration cannot affect the results.

To prepare a new sparse corpus, run this optional download step from the
Trailmark repository. It reads the pinned revisions in the manifest and
creates a fresh directory in `/tmp`. It uses HTTPS and skips submodules.
Keep the printed directory path to rerun the study or remove the checkouts.

```bash
python3 - <<'PY'
import json
import subprocess
import tempfile
from pathlib import Path

fixtures = Path("tests/fixtures/entrypoints")
data = json.loads((fixtures / "projects.json").read_text())
data["components"].extend(json.loads((fixtures / "context.json").read_text())["components"])
workspace = Path(tempfile.mkdtemp(prefix="trailmark-entrypoints-", dir="/tmp"))
print(workspace, flush=True)
for repo, project in data["projects"].items():
    checkout = workspace / repo.replace("/", "__")
    paths = set()
    for component in data["components"]:
        if component["repo"] == repo:
            paths.update(str(Path(component["root"]) / f) for f in component["files"])
            paths.update(component.get("config", []))
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    git = ["git", "-C", str(checkout)]
    subprocess.run(git + ["remote", "add", "origin", f"https://github.com/{repo}.git"], check=True)
    subprocess.run(git + ["fetch", "--depth=1", "--no-tags", "--filter=blob:none",
                          "origin", project["revision"]], check=True)
    subprocess.run(git + ["sparse-checkout", "set", "--no-cone", "--stdin"],
                   input="".join(f"/{f}\n" for f in sorted(paths)), text=True, check=True)
    subprocess.run(git + ["checkout", "--detach", project["revision"]], check=True)
PY
```

Set `WORKSPACE` to the printed path. We also replayed the final version
using only the 411 listed source files and 42 configuration files from both
manifests. All 371 original and seven wider selections reproduced the labels,
node IDs, site rules, diagnostic counts and counts of extra tags from the
larger checkouts.

Run the evaluator from Trailmark with the printed path as `WORKSPACE`.
The output includes per-label results, source node IDs and site rules.
Use `--partition study` or `--partition validation` to restrict a run.

```bash
uv run python -m tests.entrypoint_study "$WORKSPACE" --output "$WORKSPACE/result.json"
uv run python -m tests.entrypoint_study "$WORKSPACE" \
    --manifest tests/fixtures/entrypoints/context.json --output "$WORKSPACE/context.json"
```

Each component records the selected language, analysis root, source files,
usage and labels. Configuration paths are relative to the checkout.
Configuration can include a parent `pyproject.toml`, a Rocq `_CoqProject`
file or the nearest `go.mod` within the selected root. The follow-up
pins four Go manifests in the original checkouts. Source paths and
labels are unchanged. In the wider manifest, `original_index` identifies
the zero-based row in the original manifest. The optional `version` field
records a dependency declaration seen in a project manifest. It does not
establish the installed version. Labels use `[file, line, name, kind]` with an optional fifth `"file:line"` for the
registration. Lines start at one and paths are relative to the analysis
root. A name of `*` requires a unique callable starting on the given line.
A kind of `-` marks a control, `*` accepts any tag and `?` is unscored.
Only mark a component `complete` after reviewing the whole selection.
Keep new projects in the study partition until you have reserved independent
validation examples. Normal tests validate the inventory and exercise the
scorer on tiny local examples. They do not require the checkouts.

The baseline is the pre-study working tree based on
`16f94d9f475de3ee7e7ed40d4a955cce088a1fa4` with earlier uncommitted
detector changes. The commit alone cannot reproduce it. We used the same
grammar environment and changed `PYTHONPATH` to select each source tree.
Trailmark's snapshot tool digests were
`64daa1c3fb4f873f21a0838f5b2f5837bf49ab72717a521e00134669da0a9613`
before sampling,
`d5062227afee77f30abe15ab8a376c3645b611155bbd0f3639b9e673c545a442`
after the first round,
`93c72fa59bb938ad422ab7185b082381196ccf4809d21d8167f1b955d0aa44c8`
after follow-up and
`0996fe82731ff9d2dae4fc18f7cbcd3d64f08151abb94643cb53c57e2824786e`
after review. The last run reproduced the follow-up scores.

To compare directly with the committed version, use a temporary export of
that commit with the current evaluator. These revisions share the same
bundled grammars. Copy their generated C inputs from a prepared checkout.
Run the commands below from the repository root with the development
environment active. The evaluator does not modify the repositories.

```bash
reference=$(mktemp -d /tmp/trailmark-reference-XXXXXXXX)
git archive 16f94d9f475de3ee7e7ed40d4a955cce088a1fa4 src/trailmark | tar -x -C "$reference"
for path in src/trailmark/tree_sitter_custom/*/src/parser.c src/trailmark/tree_sitter_custom/*/src/tree_sitter
do
    if [ ! -e "$reference/$path" ]; then
        mkdir -p "$reference/$(dirname "$path")"
        cp -R "$path" "$reference/$path"
    fi
done
PYTHONPATH="$reference/src" python -m tests.entrypoint_study "$WORKSPACE" --output "$WORKSPACE/committed.json"
```

For a small performance check, we copied the files from zero-based component
indices 57, 110, 121, 183, 209, 276, 299 and 329 under separate directories
named by index. We ran `python -m tests.benchmark_analysis DIR --repeat 7`
with auto language selection on the same nine files, using Python 3.15.3
on arm64 macOS. Warm median analysis took 152 ms before sampling and
162 ms after follow-up. Repeating the comparison after review gave 169 ms
for the same baseline and 177 ms for the revised branch.
The graph fingerprint was stable within each run and changed across versions.
This small mixed sample gives a rough timing comparison. It does not measure
large-project performance.
