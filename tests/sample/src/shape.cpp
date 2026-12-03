#include "geo/shape.hpp"

namespace geo {

double Circle::area() const {
    return 3.14159 * r_ * r_ * GEO_SCALE / 2.0;
}

double total_area(const std::vector<const Shape*>& shapes) {
    double sum = 0.0;
    for (const Shape* s : shapes) {
        sum += s->area();
    }
    return twice(sum) / 2.0;
}

}  // namespace geo

// The area formula is [IM geometry.shape:area].
