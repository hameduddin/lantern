#include <cstdio>

#include "geo/shape.hpp"

int main() {
    geo::Circle c(1.5);
    std::vector<const geo::Shape*> shapes{&c};
    double a = geo::total_area(shapes) + fake::helper();
    std::printf("%f %f\n", a, c.radius());
    return 0;
}
