module;

#include <string>

export module greeter;

import math;

export namespace greeter {

std::string greet(const std::string& who) {
    return "Hello, " + who + "! 2+3=" + std::to_string(math::add(2, 3)) +
           ", 7^2=" + std::to_string(math::square(7));
}

}  // namespace greeter
