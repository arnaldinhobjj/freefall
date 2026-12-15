//! Manual check against a real endpoint: `cargo run -p freefall-brain-core
//! --example live_check -- <vendor:model>` with that vendor's key set.
//! Without a key it only checks that HTTPS to the vendor works.

use freefall_brain_core::providers::{self, Flow, Http, Message, Provider, ProviderConfig};

fn main() {
    let spec = std::env::args().nth(1).unwrap_or_else(|| "gemini:gemini-2.5-flash".into());
    let config = ProviderConfig::from_env();
    let mut p = providers::get_provider(&spec, &config, Http::default()).expect("provider");
    let r = p.stream(&[Message::new("user", "Reply with the word ready.")], &[], 20, &mut |t| {
        print!("{t}");
        Flow::Continue
    });
    println!();
    match r {
        Ok(()) => println!("ok: {:?}", p.timing().first_token_at.map(|t| t - p.timing().request_start)),
        Err(e) => println!("error: {e}"),
    }
}
