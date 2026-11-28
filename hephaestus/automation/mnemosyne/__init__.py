"""Host-owned Mnemosyne binding, corpus reading, learning, and delivery."""

# Keep this initializer free of runtime imports: node_validator must not depend
# on mnemosyne, and an eager import here would create that reverse edge.
