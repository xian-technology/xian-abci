// Use the same schema, prost settings and release version as the consensus client.
mod node {
    include!("../malachite-node/build.rs");

    pub fn generate() -> Result<(), Box<dyn std::error::Error>> {
        main()
    }
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    node::generate()
}
