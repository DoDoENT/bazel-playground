#include <cstdio>

import greeter;

int main() {
    std::printf("%s\n", greeter::greet("modules").c_str());
    return 0;
}
