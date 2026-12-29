<div align="center">

<img src="../assets/piggy-sol-gang.png" width="220" alt="Piggy SOL Gang cover art" />
<img src="../assets/piggy-girl-gang.png" width="220" alt="Piggy Girl Gang cover art" />
<img src="../assets/pig-mud.png" width="220" alt="Pig Mud cover art" />

<h1>🐷 Piggy Gang</h1>

<p><b>Apps and art for the whole gang — start anywhere.</b></p>

<p>
  <a href="https://piggygang.net"><img src="https://img.shields.io/badge/piggygang.net-ff5fa2?style=for-the-badge&logo=vercel&logoColor=white&labelColor=0b0710" alt="piggygang.net" /></a>
  <a href="https://discord.gg/8SjGR8Srvz"><img src="https://img.shields.io/badge/Discord-5865F2?style=for-the-badge&logo=discord&logoColor=white&labelColor=0b0710" alt="Discord" /></a>
  <a href="https://x.com/PiggySolGang"><img src="https://img.shields.io/badge/X-0b0710?style=for-the-badge&logo=x&logoColor=white" alt="X" /></a>
</p>
<p>
  <img src="https://img.shields.io/badge/Rust-0b0710?style=for-the-badge&logo=rust&logoColor=white" alt="Rust" />
  <img src="https://img.shields.io/badge/Solana-9945FF?style=for-the-badge&logo=solana&logoColor=white&labelColor=0b0710" alt="Solana" />
  <img src="https://img.shields.io/badge/Postgres-4169E1?style=for-the-badge&logo=postgresql&logoColor=white&labelColor=0b0710" alt="Postgres" />
  <img src="https://img.shields.io/badge/Next.js-0b0710?style=for-the-badge&logo=nextdotjs&logoColor=white" alt="Next.js" />
</p>

Four NFT collections on Solana, a Rust indexer that knows everything about them,
two on-chain programs anyone can read, and six web apps on top.

</div>

<hr/>

<h2 align="center">The gang</h2>

| Collection | Supply | Standard | Where |
|---|---:|---|---|
| **Piggy SOL Gang** — ten thousand piggies, straight off the chain | 7,839 | Token Metadata | [Magic Eden](https://magiceden.io/marketplace/piggy_sol_gang) |
| **Piggy Girl Gang** — pretty, fierce and dressed for it | 4,416 | Token Metadata | [Magic Eden](https://magiceden.io/marketplace/piggy_girl_gang) |
| **Piggy Gang** — meaner art, one migration at a time | 745 | Metaplex Core | [Magic Eden](https://magiceden.io/marketplace/pig_gang) |
| **Pig Mud** — straight out of the mud | 1,991 | Token Metadata | No listing yet |
| <img src="../assets/piggy-token.png" width="16" align="top" alt="" /> **$PIGGY** — the gang's coin | — | SPL, 9 decimals | [Solscan](https://solscan.io/token/FUtxQAXuC4TgQvF7C5RTRsgqHvPqn4iHhMicRZKV775E) |

<sub>Supply leaves out burned NFTs, as read from the indexer on 29 December 2026. [piggygang.net](https://piggygang.net) always shows today's.</sub>

Piggy Gang is Piggy SOL Gang in new clothes. Migrating takes two Piggy SOL Gang: both burn,
and the one you picked comes back as a Metaplex Core asset with the same number and redrawn art.
It is one transaction, so if the mint fails, neither piggy burns.

<hr/>

<h2 align="center">How it's built</h2>

- **Nobody pays to enter a raffle.** Each Piggy you enter earns an entry, up to ten, and a Full Gang — one each from Piggy SOL Gang, Piggy Girl Gang and Piggy Gang — adds three more. Entrants pay only network gas, and the rent their entries front comes back when the raffle settles.
- **The program will hold the prize.** Once it ships, prizes will sit in on-chain escrow from the moment a raffle opens, and no instruction of the program can redirect one. A VRF draw will pick the winner, and anyone will be able to recompute it from the published randomness.
- **The migration program does one thing.** It has a single instruction, no settings and no admin instruction. It knows every Piggy SOL Gang and what each one becomes, because the list is built into it.
- **Tests run the real programs.** Both programs' suites run in-process on LiteSVM, against the Metaplex programs' own bytecode from mainnet. Every deploy will be a reproducible build whose hash anyone can check on chain.
- **Your keys stay in your wallet.** Apps that connect a wallet do it through the Wallet Standard. The wallet does the signing, and no holder's key ever reaches a server.
- **Hosts die; the art doesn't.** The collections' image hosts have gone dark twice. Every file still on a third-party host is backed up — about 21 GB, with a sha256 for each — and every on-chain URI is moving to our own domain, assets.piggygang.net, so the next storage move is a rewrite, not another on-chain update.

<hr/>

<h2 align="center">Open source</h2>

The programs that hold the prizes, pick the winners and burn the piggies are public, so anyone can
check what they do. The apps and the services behind them are private.

| Repo | Lang | What it is | License | Status |
|---|---|---|---|---|
| [`raffles`](https://github.com/piggygang/raffles) | Rust | The Anchor program behind Raffles — prize escrow, free entries, the draw and rent refunds | MIT | 🔨 Building |
| [`migration`](https://github.com/piggygang/migration) | Rust | The Anchor program behind Migration — burns two Piggy SOL Gang and creates one Piggy Gang, or does nothing | MIT | 🔨 Building |

Both are unaudited, and neither is deployed yet. When they are, you can build them yourself and check
that the hash on chain matches.

Found a security issue? Please don't open a public issue. Our [security policy](https://github.com/piggygang/.github/blob/main/SECURITY.md)
says where to report it in private.

<hr/>

<h2 align="center">Apps & services</h2>

| App | What it does | Status |
|---|---|---|
| **Indexer API** | Every Piggy NFT — traits, owners and full history — over a REST API | ✅ **Live** · [api.indexer.piggygang.net](https://api.indexer.piggygang.net/v1/collections) |
| **Explorer** | Search the collections by trait, look up a wallet, read an NFT's history | ✅ **Live** · [explorer.piggygang.net](https://explorer.piggygang.net) |
| **DressMe** | Dress your piggy up in any traits you like and download the picture | ✅ **Live** · [dressme.piggygang.net](https://dressme.piggygang.net) |
| **Raffles** | Free raffles for holders — nobody ever pays to enter | 🧪 Preview · [raffles.piggygang.net](https://raffles.piggygang.net) |
| **Migration** | Swap your piggy to the new art — two Piggy SOL Gang in, one Piggy Gang out | 🧪 Preview · [migrate.piggygang.net](https://migrate.piggygang.net) |
| **Alpha Art** | alpha.art coming back as a Solana NFT marketplace | 🧪 Preview · [alpha.art](https://alpha.art) |
| **The hub** | Every app and collection in one place | ✅ **Live** · [piggygang.net](https://piggygang.net) |

**Next up**

- **Raffles v1** — the program, a draw crank and the app, through devnet acceptance to mainnet.
- **Collection upgrades** — every collection's metadata on assets.piggygang.net, Pig Mud's image back, certified Piggy SOL Gang and Piggy Girl Gang collections, and full Piggy Gang history in Explorer.
- **Migration** — an outside review of the program, then migrate.piggygang.net opens to every holder.

<hr/>

<h2 align="center">The stack</h2>

<div align="center">

On chain, both programs are Anchor 1.2 on Rust 1.95, tested in-process on LiteSVM.
Behind the apps, the services are Rust too, on actix-web and Postgres.
The web apps share one stack: Next.js, React, Tailwind CSS and TypeScript.

<p>
  <img src="https://img.shields.io/badge/Rust-0b0710?style=flat-square&logo=rust&logoColor=white" alt="Rust" />
  <img src="https://img.shields.io/badge/Actix-0b0710?style=flat-square&logo=actix&logoColor=white" alt="Actix" />
  <img src="https://img.shields.io/badge/Solana-9945FF?style=flat-square&logo=solana&logoColor=white&labelColor=0b0710" alt="Solana" />
  <img src="https://img.shields.io/badge/Postgres-4169E1?style=flat-square&logo=postgresql&logoColor=white&labelColor=0b0710" alt="Postgres" />
  <img src="https://img.shields.io/badge/TypeScript-3178C6?style=flat-square&logo=typescript&logoColor=white&labelColor=0b0710" alt="TypeScript" />
  <img src="https://img.shields.io/badge/Next.js-0b0710?style=flat-square&logo=nextdotjs&logoColor=white" alt="Next.js" />
  <img src="https://img.shields.io/badge/React-149ECA?style=flat-square&logo=react&logoColor=white&labelColor=0b0710" alt="React" />
  <img src="https://img.shields.io/badge/Tailwind%20CSS-06B6D4?style=flat-square&logo=tailwindcss&logoColor=white&labelColor=0b0710" alt="Tailwind CSS" />
</p>

</div>

<hr/>

<div align="center">

**[piggygang.net](https://piggygang.net)** · **[Discord](https://discord.gg/8SjGR8Srvz)** · **[X](https://x.com/PiggySolGang)** · **[GitHub](https://github.com/piggygang)**

<sub>Piggy SOL Gang · Piggy Girl Gang · Piggy Gang · Pig Mud · $PIGGY</sub>

<sub>CI runs on <a href="https://runs-on.com">RunsOn</a> runners in our own AWS account.</sub>

</div>
