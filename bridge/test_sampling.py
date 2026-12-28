import statistics
import unittest

from experiments import Distribution, Target, draws


class Sampling(unittest.TestCase):
    target = Target(parameter='VC', scenario='SC_0', row=0, column='2025')

    def test_bounded_marginals_and_correlation(self):
        inputs = [Distribution(target=self.target, low=1, high=5, **params) for params in (
            dict(distribution='lognormal', mean=.5, sigma=.5), dict(distribution='beta', alpha=2, beta=2),
            dict(distribution='empirical', values=[1,2,5]))]
        corr = [[1,.9,0],[.9,1,0],[0,0,1]]
        for method in ('random', 'latin_hypercube'):
            rows = list(draws(inputs, 200, 3, method, corr))
            self.assertEqual(rows, list(draws(inputs, 200, 3, method, corr)))
            x,y,z = zip(*rows)
            self.assertTrue(all(1 <= v <= 5 for v in x+y))
            self.assertEqual(set(z), {1,2,5})
            self.assertGreater(statistics.correlation(x,y), .75)
        with self.assertRaises(ValueError):
            list(draws(inputs, 10, 1, 'random', [[1,1,0],[1,1,0],[0,0,1]]))

    def test_morris_and_sobol_on_additive_response(self):
        from uncertainty import design, indices
        for method in ('morris','sobol'):
            points = design(method, 2, 5000, 9)
            values = [a+2*b for a,b in points]
            result = indices(method, points, values, 2)
            if method=='morris':
                self.assertAlmostEqual(result[0]['mu_star'], 1)
                self.assertAlmostEqual(result[1]['mu_star'], 2)
            else:
                self.assertAlmostEqual(result[0]['total'], .2, delta=.035)
                self.assertAlmostEqual(result[1]['first'], .8, delta=.035)
