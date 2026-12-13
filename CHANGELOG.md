# [1.16.0](https://github.com/polarpoint-io/agenthive/compare/v1.15.1...v1.16.0) (2026-12-13)


### Bug Fixes

* address review on [#16](https://github.com/polarpoint-io/agenthive/issues/16) - all four findings were real ([a1ba23c](https://github.com/polarpoint-io/agenthive/commit/a1ba23c5c3bdf705ae03b39c79596212b07bbd5d))


### Features

* authorities and fact guard ([5b3be14](https://github.com/polarpoint-io/agenthive/commit/5b3be146e7140e4af75544b5c26f43c4a1be1fec))
* **governance:** close the fact hole, and stop copying facts that belong elsewhere ([83ed2d3](https://github.com/polarpoint-io/agenthive/commit/83ed2d3523be930050cacb61e92a4513170b58f1))
* **retrieval:** order a neighbourhood by relevance, provenance and use ([3760c11](https://github.com/polarpoint-io/agenthive/commit/3760c11b60565a204ab59b025270d7419fae3687))

## [1.15.1](https://github.com/polarpoint-io/agenthive/compare/v1.15.0...v1.15.1) (2026-12-10)


### Bug Fixes

* **ui:** a stale page and silent failures made the queue look broken ([43bbf89](https://github.com/polarpoint-io/agenthive/commit/43bbf897f2c46031fe47071a3e3a7b3944dd29de))
* **ui:** a stale page and silent failures made the queue look broken ([7b51337](https://github.com/polarpoint-io/agenthive/commit/7b5133754483318ae546f60524dc18e3e8f0f8f1))

# [1.15.0](https://github.com/polarpoint-io/agenthive/compare/v1.14.1...v1.15.0) (2026-12-09)


### Bug Fixes

* auth token TTL ([452b45c](https://github.com/polarpoint-io/agenthive/commit/452b45cfc6543442c977dd7e8d38844137e2d74a))
* **auth:** a token TTL was a coin flip, not a floor ([5a20158](https://github.com/polarpoint-io/agenthive/commit/5a20158b04d45a093ba5f167d8fc5be04b2fbc2e))
* **ci:** the UI smoke test still had the pipe race it claimed to have fixed ([2f50509](https://github.com/polarpoint-io/agenthive/commit/2f505097ee98c58b13afec50b3c75f0c439e9cb2))
* **ci:** the UI smoke test still had the pipe race it claimed to have… ([546a515](https://github.com/polarpoint-io/agenthive/commit/546a515ee4026fa46f48e806a5593217493b39ae))
* **db:** model_fit used an output alias in HAVING, which Postgres rejects ([4224c45](https://github.com/polarpoint-io/agenthive/commit/4224c452c79c470d553bcf707df35902730966ee))


### Features

* grade every note for agent usefulness, add bulk review, brand mark and DESIGN.md ([6749bfe](https://github.com/polarpoint-io/agenthive/commit/6749bfe4775f79d144b8c761a5d4db93ee3acbf7))
* **metrics:** label every per-team series with team, and auto-approve by grade ([22ff8ec](https://github.com/polarpoint-io/agenthive/commit/22ff8eca05d8cee8dcd67929cef37844b4f231bb))
* price tokens as money, measure usage from outside, and gate unfindable titles ([895a2c9](https://github.com/polarpoint-io/agenthive/commit/895a2c95b41b1c949d500f6df512f8ff2f959d2c))

## [1.14.1](https://github.com/polarpoint-io/agenthive/compare/v1.14.0...v1.14.1) (2026-12-04)


### Bug Fixes

* **db:** pass the env-fact LIKE pattern as a parameter ([8dfa453](https://github.com/polarpoint-io/agenthive/commit/8dfa453b740a43954369be2ba1a62a63787b2d07))
* **db:** pass the env-fact LIKE pattern as a parameter ([d198430](https://github.com/polarpoint-io/agenthive/commit/d1984303dd9ad6449e1619ad783601c0274cc44f))

# [1.14.0](https://github.com/polarpoint-io/agenthive/compare/v1.13.0...v1.14.0) (2026-11-26)


### Bug Fixes

* implement user token rotation and revocation logic ([dc0667e](https://github.com/polarpoint-io/agenthive/commit/dc0667ed4d257c9eba4c6344f883bf67809029cd))


### Features

* **ui:** rotate or reissue a user's token from the Users card ([662f0b0](https://github.com/polarpoint-io/agenthive/commit/662f0b02b79fb50c8a47366a345c8f0fd90b68af))
* **ui:** rotate or reissue a user's token from the Users card ([1d3ef5e](https://github.com/polarpoint-io/agenthive/commit/1d3ef5e6da58d577725d0b4f842bc4965094ec44))

# [1.13.0](https://github.com/polarpoint-io/agenthive/compare/v1.12.0...v1.13.0) (2026-11-23)


### Features

* **insights:** suggest alias candidates from scored retrieval misses ([c7085cb](https://github.com/polarpoint-io/agenthive/commit/c7085cbcf02f567f4f2a4a26d4dd40fc81ba82c2))
* **insights:** suggest alias candidates from scored retrieval misses ([d90735d](https://github.com/polarpoint-io/agenthive/commit/d90735d2cb26ee7cec3b3026107297c5859f687b))

# [1.12.0](https://github.com/polarpoint-io/agenthive/compare/v1.11.0...v1.12.0) (2026-11-02)


### Bug Fixes

* **tokens:** make disclosure happen by default, and measure the real cost ([2a130f0](https://github.com/polarpoint-io/agenthive/commit/2a130f062be810b5a72cd61e65995ba292dbdcfb))


### Features

* evidence that memory helps, and corroboration that it is still true ([87c6f59](https://github.com/polarpoint-io/agenthive/commit/87c6f5942c68c70cd017a348e2b118c45f845104))
* **facts:** environment facts, and tool-usage evidence pooled per team ([2e68089](https://github.com/polarpoint-io/agenthive/commit/2e680891257757df588f2d58e6eea7af611ad800))

# [1.11.0](https://github.com/polarpoint-io/agenthive/compare/v1.10.0...v1.11.0) (2026-10-17)


### Bug Fixes

* **aliases:** store keys whole, resolve by id, always clear on rejection ([fd94ade](https://github.com/polarpoint-io/agenthive/commit/fd94adef50ef4b01874307f161a90383ac075665)), closes [#7](https://github.com/polarpoint-io/agenthive/issues/7)
* **tests:** put the repo root on sys.path in test_insights_unit ([76d4ec2](https://github.com/polarpoint-io/agenthive/commit/76d4ec270fe2a5f355b8c27d7f39a34dfd7c9821))


### Features

* make the memory graph improve itself, and automate half the gate ([dd0ed94](https://github.com/polarpoint-io/agenthive/commit/dd0ed944611ca119dbfea43429ed40e84b50a72f))
* make the memory graph improve itself, and automate half the gate ([3989d48](https://github.com/polarpoint-io/agenthive/commit/3989d48a3640f497c93e4bcf0ce73410a858333f))
* memory processing ([ce171bd](https://github.com/polarpoint-io/agenthive/commit/ce171bd6763ed3b1550b91806a0c826599e9c8af))
* **retrieval:** anchor aliases, and fix rejection not clearing the cache ([6d7c2b8](https://github.com/polarpoint-io/agenthive/commit/6d7c2b82d8aac2898609467a48d9c26ed4ccf5f1))


### Performance Improvements

* **gate:** narrow the duplicate check in SQL instead of scanning ([5064274](https://github.com/polarpoint-io/agenthive/commit/5064274853bfd5645ec8eff18d9d784d6892a551))

# [1.10.0](https://github.com/polarpoint-io/agenthive/compare/v1.9.0...v1.10.0) (2026-10-17)


### Features

* **retrieval:** add progressive-disclosure index and fetch layers ([0a3a5e3](https://github.com/polarpoint-io/agenthive/commit/0a3a5e3756654009e96833fc854786579cd64f7f))

# [1.9.0](https://github.com/polarpoint-io/agenthive/compare/v1.8.0...v1.9.0) (2026-10-08)


### Features

* **metrics:** count token savings only when a note is served ([84c81c1](https://github.com/polarpoint-io/agenthive/commit/84c81c14000016735a8f29012c8394e1c19fe2d4))
* **metrics:** count token savings only when a note is served ([610317f](https://github.com/polarpoint-io/agenthive/commit/610317f7c57e0f5c6e75e220f4976824506f19d8))

# [1.8.0](https://github.com/polarpoint-io/agenthive/compare/v1.7.1...v1.8.0) (2026-10-08)


### Features

* update README with node status and MCP details ([667571e](https://github.com/polarpoint-io/agenthive/commit/667571eac7f5879facde487fe5adf2f61c3537ca))

## [1.7.1](https://github.com/polarpoint-io/agenthive/compare/v1.7.0...v1.7.1) (2026-10-08)


### Bug Fixes

* **ci:** load a single platform on pull request image builds ([d58e3b3](https://github.com/polarpoint-io/agenthive/commit/d58e3b31d195fc868e21b46f79e24c5108028928))
* **ci:** load a single platform on pull request image builds ([06538ca](https://github.com/polarpoint-io/agenthive/commit/06538caad2f1fb973979fdb45531f3fdf2296cae))

# [1.7.0](https://github.com/polarpoint-io/agenthive/compare/v1.6.1...v1.7.0) (2026-10-07)


### Features

* **retrieval:** match paraphrased titles by token overlap ([05ae941](https://github.com/polarpoint-io/agenthive/commit/05ae941bb965a8935699d6bd3a18e10e13aff39f))
* **retrieval:** match paraphrased titles by token overlap ([76d8fc2](https://github.com/polarpoint-io/agenthive/commit/76d8fc234e2ea6437297d95a578d91afdd412055))

## [1.6.1](https://github.com/polarpoint-io/agenthive/compare/v1.6.0...v1.6.1) (2026-09-13)


### Bug Fixes

* **release:** let semantic-release-helm3 bump appVersion too ([6d8abd2](https://github.com/polarpoint-io/agenthive/commit/6d8abd202d8d4551b6a1fa5b165b98e858377389))

# [1.6.0](https://github.com/polarpoint-io/agenthive/compare/v1.5.0...v1.6.0) (2026-09-13)


### Features

* **helm:** add an optional standalone review-UI deployment ([7bb697d](https://github.com/polarpoint-io/agenthive/commit/7bb697d94dd98a5e8d902cc827032435288a3759))

# [1.5.0](https://github.com/polarpoint-io/agenthive/compare/v1.4.0...v1.5.0) (2026-09-13)


### Features

* **ui:** add a standalone nginx container for the review UI ([d28e315](https://github.com/polarpoint-io/agenthive/commit/d28e3152009a815d21c052d44eec9147e20238f0))

# [1.4.0](https://github.com/polarpoint-io/agenthive/compare/v1.3.0...v1.4.0) (2026-09-13)


### Features

* **ui:** stop assuming the review UI shares an origin with the API ([93ad1ac](https://github.com/polarpoint-io/agenthive/commit/93ad1acc4ddba78622ceccaaffc696cd8bac7afa))

# [1.3.0](https://github.com/polarpoint-io/agenthive/compare/v1.2.0...v1.3.0) (2026-09-13)


### Features

* **server:** support hosting the review UI in a separate container ([0f49b66](https://github.com/polarpoint-io/agenthive/commit/0f49b662819fb6d515b647a342cedf7bb1d1d339))

# [1.2.0](https://github.com/polarpoint-io/agenthive/compare/v1.1.2...v1.2.0) (2026-09-13)


### Features

* **mcp:** expose retrieve_context/log_session as MCP tools ([7966f7d](https://github.com/polarpoint-io/agenthive/commit/7966f7d2515972b354c0e7f5345bc0c499c71252))

## [1.1.2](https://github.com/polarpoint-io/agenthive/compare/v1.1.1...v1.1.2) (2026-09-13)


### Bug Fixes

* **ci:** grant packages:write to the release job ([60168cf](https://github.com/polarpoint-io/agenthive/commit/60168cfc189b17c91836c1918c4bfb352b1d85a2))

## [1.1.1](https://github.com/polarpoint-io/agenthive/compare/v1.1.0...v1.1.1) (2026-09-13)


### Bug Fixes

* **security:** use a numeric UID/GID for the container user ([e1a6180](https://github.com/polarpoint-io/agenthive/commit/e1a618074f9bd54d35c196049ff69519775d8c1b))

# [1.1.0](https://github.com/polarpoint-io/agenthive/compare/v1.0.0...v1.1.0) (2026-09-12)


### Features

* **auth:** add Azure AD sign-in for the review UI, humans only ([9008342](https://github.com/polarpoint-io/agenthive/commit/90083427be4b2e7c27e830f15414a2bdad40605b))

# 1.0.0 (2026-09-12)


### Features

* **auth,tracing:** add token expiry and head-based trace sampling ([7c48cb5](https://github.com/polarpoint-io/agenthive/commit/7c48cb59534ee5ba3620fafb5e5260c24b252511))
