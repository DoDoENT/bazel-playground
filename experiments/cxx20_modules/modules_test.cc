#include <gtest/gtest.h>

import math;
import greeter;

TEST(Cxx20Modules, Math) {
    static_assert(math::add(2, 3) == 5);
    EXPECT_EQ(math::square(7), 49);
}

TEST(Cxx20Modules, Greeter) {
    EXPECT_EQ(greeter::greet("ios"), "Hello, ios! 2+3=5, 7^2=49");
}
