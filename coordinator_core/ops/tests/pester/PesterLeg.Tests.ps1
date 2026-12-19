Describe 'PesterLeg' {
    It 'adds numbers' {
        (1 + 1) | Should -Be 2
    }
    It 'joins strings' {
        ('a' + 'b') | Should -Be 'ab'
    }
}
